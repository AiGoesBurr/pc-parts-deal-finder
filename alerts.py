"""Small server-side price-alert service.

Storage is Upstash Redis when configured, with an atomic JSON file fallback for
local development. Email delivery uses Resend. The feature is opt-in:
ALERTS_ENABLED=1, RESEND_API_KEY and ALERT_FROM_EMAIL are required. On a public
deployment, configure Upstash as well so alerts survive a restart.
"""
import html
import json
import logging
import math
import os
import re
import secrets
import threading
import time
from datetime import date

import requests

from cache import CURRENCY_SYMBOL, REGION_CURRENCY
from lib import redis as upstash
from store_sync import optimistic_update

logger = logging.getLogger(__name__)

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
STORE_FILE = os.path.join(DATA_DIR, "alerts.json")
RESEND_KEY = os.environ.get("RESEND_API_KEY")
FROM_EMAIL = os.environ.get("ALERT_FROM_EMAIL")
BASE_URL = (
    os.environ.get("ALERT_BASE_URL") or os.environ.get("SITE_URL") or ""
).rstrip("/")
STORE_KEY = "pcparts:alerts"
STORAGE_ERROR = object()
MAX_RECORDS = 5000
MAX_PER_EMAIL = 50
UNCONFIRMED_TTL = 14 * 86400
CONFIRMATION_COOLDOWN = 60
# A single address may request many different parts at once. Limit how many
# confirmation emails it can receive so the public form cannot be used to
# flood an inbox or burn the email provider quota.
EMAIL_CONFIRMATION_COOLDOWN = 5 * 60
EMAIL_CONFIRMATIONS_PER_DAY = 20
_LOCK = threading.RLock()  # legacy lock object; kept for compatibility/tests
_MUTATION_LOCK = threading.Lock()
_SUPPRESSION_MUTATION_LOCK = threading.Lock()
_RUN_LOCK = threading.Lock()
SUPPRESS_FILE = os.path.join(DATA_DIR, "alert_suppressions.json")
SUPPRESS_KEY = "pcparts:alert_suppressions"
MAX_SUPPRESSED = 5000


def enabled():
    if os.environ.get("ALERTS_ENABLED") != "1":
        return False
    if not (RESEND_KEY and FROM_EMAIL):
        return False
    if os.environ.get("RENDER") and not (upstash.configured() and BASE_URL):
        return False
    return True


def storage_label():
    return "upstash" if upstash.configured() else "file"


def _finite(value, default=None):
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


def _clean_record(raw):
    """Return a safe alert record, or None when required fields are invalid."""
    if not isinstance(raw, dict):
        return None
    email = str(raw.get("email") or "").strip().lower()
    token = raw.get("token")
    cat = raw.get("cat")
    name = raw.get("name")
    if not (
        email and "@" in email
        and isinstance(token, str) and token.strip()
        and isinstance(cat, str) and cat.strip()
        and isinstance(name, str) and name.strip()
    ):
        return None
    target = _finite(raw.get("target"))
    if target is None or target <= 0:
        return None
    record = dict(raw)
    record.update({
        "email": email,
        "token": token,
        "cat": cat.strip(),
        "name": " ".join(name.split())[:300],
        "slug": str(raw.get("slug") or "")[:200],
        "region": str(raw.get("region") or "us").strip().lower()[:5] or "us",
        "target": target,
        "confirmed": bool(raw.get("confirmed")),
        "created_at": _finite(raw.get("created_at"), 0.0),
        "confirmation_sent_at": _finite(raw.get("confirmation_sent_at"), 0.0),
        "confirmed_at": _finite(raw.get("confirmed_at")),
        "pending_target": _finite(raw.get("pending_target")),
        "pending_token": str(raw.get("pending_token") or "") or None,
    })
    for field in ("last_sent", "last_digest"):
        value = raw.get(field)
        record[field] = value if isinstance(value, str) and value else None
    if record.get("pending_target") is None:
        record.pop("pending_target", None)
    if record.get("pending_token") is None:
        record.pop("pending_token", None)
    return record


def _load_all():
    """Return the stored list, or None when storage cannot be read safely.

    A failed Upstash read must never be treated as an empty store; callers
    write the list back after subscribing and would otherwise erase every
    other alert. Malformed records are dropped so one bad entry cannot crash
    the public subscribe or cron endpoints.
    """
    if upstash.configured():
        try:
            raw = upstash.get(STORE_KEY)
            if not raw:
                return []
            data = json.loads(raw)
            if not isinstance(data, list):
                return None
            return [entry for item in data for entry in (_clean_record(item),) if entry]
        except Exception:
            return None
    try:
        with open(STORE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
            if not isinstance(data, list):
                return None
            return [entry for item in data for entry in (_clean_record(item),) if entry]
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return None


def _save_all(records):
    raw = json.dumps(records, ensure_ascii=False)
    if upstash.configured():
        upstash.set(STORE_KEY, raw)
        return True
    os.makedirs(os.path.dirname(STORE_FILE), exist_ok=True)
    tmp = STORE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, STORE_FILE)
    return True


def _save_checked(records):
    try:
        return _save_all(records) is not False
    except Exception:
        return False


def _load_suppressed():
    """Return suppressions, or None when a configured store is unreadable."""
    if upstash.configured():
        try:
            data = upstash.get_json_strict(SUPPRESS_KEY)
        except Exception as exc:
            logger.warning("alert suppression read failed: %s", exc)
            return None
        if data is None:
            return []
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        logger.warning(
            "alert suppression store has unexpected shape: %s", type(data).__name__
        )
        return None
    try:
        with open(SUPPRESS_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        logger.warning(
            "alert suppression file has unexpected shape: %s", type(data).__name__
        )
        return None
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return None


def _save_suppressed(records):
    records = records[-MAX_SUPPRESSED:]
    if upstash.configured():
        try:
            upstash.set_json(SUPPRESS_KEY, records)
            return True
        except Exception as exc:
            logger.warning("alert suppression write failed: %s", exc)
            return False
    try:
        os.makedirs(os.path.dirname(SUPPRESS_FILE), exist_ok=True)
        tmp = SUPPRESS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(records, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, SUPPRESS_FILE)
        return True
    except OSError as exc:
        logger.warning("alert suppression file write failed: %s", exc)
        return False


def _suppressed_emails():
    """Return the lower-cased suppressed addresses, or None if unreadable."""
    suppressions = _load_suppressed()
    if suppressions is None:
        return None
    return {
        str(item.get("email") or "").strip().lower()
        for item in suppressions
        if isinstance(item, dict)
    }


def is_suppressed(email):
    email = str(email or "").strip().lower()
    if not email:
        return False
    suppressions = _load_suppressed()
    if suppressions is None:
        # Fail closed for delivery: do not email an address whose suppression
        # state cannot be verified.
        logger.warning("alert suppression store is unreadable; blocking delivery")
        return True
    return any(item.get("email") == email for item in suppressions)


def suppress(email, reason="bounce"):
    """Stop future alert mail to an address after a bounce or complaint.

    Return the number of removed alert records, or None when the configured
    store cannot be read or written and the event must be retried.
    """
    email = str(email or "").strip().lower()
    if not email:
        return 0
    if _load_all() is None:
        return None

    def add_suppression(suppressions):
        suppressions = [
            item for item in suppressions
            if isinstance(item, dict) and item.get("email") != email
        ]
        suppressions.append({
            "email": email,
            "reason": str(reason)[:40],
            "at": time.time(),
        })
        return True, suppressions[-MAX_SUPPRESSED:]

    if not optimistic_update(
        _load_suppressed, _save_suppressed, add_suppression,
        _SUPPRESSION_MUTATION_LOCK,
        unavailable=False, write_failed=False,
        remote_lock_key=SUPPRESS_KEY,
    ):
        return None

    def mutate(records):
        kept = [record for record in records if record.get("email") != email]
        if len(kept) == len(records):
            return 0, None
        return len(records) - len(kept), kept

    return optimistic_update(
        _load_all, _save_checked, mutate, _MUTATION_LOCK,
        unavailable=None, write_failed=None,
        remote_lock_key=STORE_KEY,
    )


def _header_text(value, limit=150):
    return " ".join(str(value or "").split())[:limit]


def _token_equal(stored, supplied):
    """Constant-time token check that rejects missing/malformed values."""
    left, right = str(stored or ""), str(supplied or "")
    if not left or not right:
        return False
    try:
        return secrets.compare_digest(left, right)
    except (TypeError, ValueError):
        return False


def _region_for(record_or_region):
    region = (
        record_or_region.get("region")
        if isinstance(record_or_region, dict) else record_or_region
    )
    region = str(region or "us").strip().lower()
    return region if region in REGION_CURRENCY else "us"


def _region_prefix(region):
    return "" if region == "us" else "/" + region


def _money(region, value):
    currency = REGION_CURRENCY.get(_region_for(region), "USD")
    symbol = CURRENCY_SYMBOL.get(currency, "$")
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError):
        return ""
    if not math.isfinite(amount):
        return ""
    return f"{symbol}{amount:.2f}"


def _send(to_email, subject, html_body, text_body, token, base_url=None,
          region="us"):
    if not (RESEND_KEY and FROM_EMAIL):
        return False, "email provider not configured"
    root = (base_url or BASE_URL or "").rstrip("/")
    prefix = _region_prefix(_region_for(region))
    try:
        response = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {RESEND_KEY}", "Content-Type": "application/json"},
            json={
                "from": FROM_EMAIL,
                "to": [to_email],
                "subject": subject,
                "html": html_body,
                "text": text_body,
                "headers": {
                    "List-Unsubscribe": f"<{root}{prefix}/alerts/unsubscribe?token={token}>",
                    "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
                },
            },
            timeout=12,
        )
    except requests.RequestException:
        return False, "email provider request failed"
    if response.status_code >= 400:
        return False, f"email provider returned {response.status_code}"
    return True, ""


def _confirm_url(base_url, token, region="us"):
    root = base_url or BASE_URL or ""
    prefix = _region_prefix(_region_for(region))
    return f"{root.rstrip('/')}{prefix}/alerts/confirm?token={token}"


def _unsubscribe_url(base_url, token, region="us"):
    root = base_url or BASE_URL or ""
    prefix = _region_prefix(_region_for(region))
    return f"{root.rstrip('/')}{prefix}/alerts/unsubscribe?token={token}"


def _manage_url(base_url, token, region="us"):
    root = base_url or BASE_URL or ""
    prefix = _region_prefix(_region_for(region))
    return f"{root.rstrip('/')}{prefix}/alerts/manage?token={token}"


def _send_with_region(to_email, subject, html_body, text_body, token,
                      base_url=None, region="us"):
    """Call ``_send`` with region metadata while tolerating legacy test stubs."""
    try:
        return _send(
            to_email, subject, html_body, text_body, token, base_url,
            region=region,
        )
    except TypeError:
        return _send(to_email, subject, html_body, text_body, token, base_url)


def _send_confirmation(record, base_url):
    name = html.escape(record["name"])
    region = _region_for(record)
    target_text = _money(region, record["target"])
    confirm = _confirm_url(base_url, record["token"], region)
    manage = _manage_url(base_url, record["token"], region)
    subject = f"Confirm your price alert for {_header_text(record['name'])}"
    text = (
        f"Confirm your price alert for {record['name']} at {target_text}.\n\n"
        f"{confirm}\n\n"
        f"Manage this alert later: {manage}\n\n"
        f"If you did not request this, ignore this email.\n"
    )
    body = (
        f"<p>Confirm your price alert for <strong>{name}</strong> at "
        f"{html.escape(target_text)}.</p>"
        f"<p><a href=\"{html.escape(confirm)}\">Confirm the alert</a></p>"
        f"<p class=\"small\"><a href=\"{html.escape(manage)}\">Manage this alert</a></p>"
        f"<p>If you did not request this, ignore this email.</p>"
    )
    return _send_with_region(
        record["email"], subject, body, text, record["token"], base_url,
        region=region,
    )


def _send_alert(record, price, base_url):
    name = html.escape(record["name"])
    root = (base_url or BASE_URL or "").rstrip("/")
    region = _region_for(record)
    prefix = _region_prefix(region)
    link = f"{root}{prefix}/part/{record['cat']}/{record.get('slug') or ''}"
    unsub = _unsubscribe_url(base_url, record["token"], region)
    manage = _manage_url(base_url, record["token"], region)
    price_text = _money(region, price)
    target_text = _money(region, record["target"])
    subject = f"Price drop: {_header_text(record['name'])} is now {price_text}"
    text = (
        f"{record['name']} is now {price_text} (target {target_text}).\n\n"
        f"{link}\n\nManage: {manage}\nUnsubscribe: {unsub}\n"
    )
    body = (
        f"<p><strong>{name}</strong> is now <strong>{html.escape(price_text)}</strong> "
        f"(your target was {html.escape(target_text)}).</p>"
        f"<p><a href=\"{html.escape(link)}\">View the part page</a></p>"
        f"<p class=\"small\"><a href=\"{html.escape(manage)}\">Manage this alert</a> &middot; "
        f"<a href=\"{html.escape(unsub)}\">Unsubscribe</a></p>"
    )
    return _send_with_region(
        record["email"], subject, body, text, record["token"], base_url,
        region=region,
    )


def _confirmation_history(record):
    """Return send timestamps for one record (new list or legacy timestamp)."""
    history = record.get("confirmation_sends")
    if isinstance(history, list):
        values = [_finite(item, 0.0) for item in history]
        return [value for value in values if value]
    sent_at = _finite(record.get("confirmation_sent_at"), 0.0)
    return [sent_at] if sent_at else []


def subscribe(email, cat, name, target, region, slug, base_url):
    email = " ".join(str(email or "").strip().lower().split())[:200]
    cat = str(cat or "").strip()
    name = " ".join(str(name or "").split())[:300]
    region = _region_for(region)
    slug = str(slug or "")[:200]
    target_value = _finite(target)
    if not email or not cat or not name or target_value is None or target_value <= 0:
        return False, "invalid alert request"
    now = time.time()
    suppressions = _load_suppressed()
    if suppressions is None:
        return False, "alert storage is unavailable"
    if any(item.get("email") == email for item in suppressions):
        return False, "this email address cannot receive alerts"

    def mutate(records):
        records = [
            record for record in records
            if record.get("confirmed")
            or now - float(record.get("created_at") or 0) < UNCONFIRMED_TTL
        ]
        existing = next(
            (r for r in records if r.get("email") == email and r.get("cat") == cat and r.get("name") == name),
            None,
        )
        day_ago = now - 86400
        email_sends = []
        for other in records:
            if other.get("email") != email:
                continue
            for sent_at in _confirmation_history(other):
                if sent_at >= day_ago:
                    email_sends.append(sent_at)
        email_allowed = (
            len(email_sends) < EMAIL_CONFIRMATIONS_PER_DAY
            and (not email_sends
                 or now - max(email_sends) >= EMAIL_CONFIRMATION_COOLDOWN)
        )
        if existing and existing.get("confirmed"):
            if (existing.get("target") == target_value
                    and existing.get("region") == region
                    and existing.get("slug") == slug):
                return (True, "This alert is already active."), None
            if not email_allowed:
                return (True, "confirmation email already sent recently; try again later"), None
            # Keep the existing confirmed alert active until the address owner
            # proves control of the new confirmation link. An unauthenticated
            # resubmission can no longer disable or retarget it.
            pending_token = secrets.token_urlsafe(24)
            previous_pending = {
                field: existing.get(field)
                for field in (
                    "pending_token", "pending_target", "pending_region",
                    "pending_slug", "confirmation_sent_at", "confirmation_sends",
                )
                if field in existing
            }
            history = [
                stamp for stamp in _confirmation_history(existing)
                if stamp >= day_ago
            ]
            history.append(now)
            existing.update({
                "pending_token": pending_token,
                "pending_target": target_value,
                "pending_region": region,
                "pending_slug": slug,
                "confirmation_sent_at": now,
                "confirmation_sends": history[-EMAIL_CONFIRMATIONS_PER_DAY * 2:],
            })
            send_record = dict(existing)
            send_record.update({
                "token": pending_token,
                "target": target_value,
                "region": region,
                "slug": slug,
            })
            return {
                "send_now": True,
                "record": send_record,
                "previous": previous_pending,
                "mode": "pending",
                "was_new": False,
            }, records

        previous = None
        was_new = False
        if existing:
            last_sent_at = _finite(existing.get("confirmation_sent_at"), 0.0)
            send_now = email_allowed and now - last_sent_at >= CONFIRMATION_COOLDOWN
            if not send_now:
                # Do not mutate an existing alert when no confirmation email
                # can be sent right now; keep the previously emailed token valid.
                return (True, "confirmation email already sent recently; try again later"), None
            previous = dict(existing)
            history = [
                stamp for stamp in _confirmation_history(existing)
                if stamp >= day_ago
            ]
            history.append(now)
            existing.update({
                "target": target_value,
                "region": region,
                "slug": slug,
                "token": secrets.token_urlsafe(24),
                "confirmed": False,
                "confirmed_at": None,
                "last_sent": None,
                "confirmation_sent_at": now,
                "confirmation_sends": history[-EMAIL_CONFIRMATIONS_PER_DAY * 2:],
            })
            record = existing
            mode = "unconfirmed"
        else:
            if sum(1 for r in records if r.get("email") == email) >= MAX_PER_EMAIL:
                return (False, "too many alerts for this email"), None
            if len(records) >= MAX_RECORDS:
                return (False, "alert limit reached"), None
            # A throttled new request must not create an unconfirmed orphan
            # record that consumes per-address and global limits.
            if not email_allowed:
                return (True, "confirmation email already sent recently; try again later"), None
            token = secrets.token_urlsafe(24)
            record = {
                "token": token,
                "email": email,
                "cat": cat,
                "name": name,
                "slug": slug,
                "target": target_value,
                "region": region,
                "confirmed": False,
                "created_at": now,
                "last_sent": None,
                "confirmation_sent_at": now,
                "confirmation_sends": [now],
            }
            records.append(record)
            was_new = True
            mode = "new"
        return {
            "send_now": True,
            "record": dict(record),
            "previous": previous,
            "mode": mode,
            "was_new": was_new,
        }, records

    outcome = optimistic_update(
        _load_all, _save_checked, mutate, _MUTATION_LOCK,
        unavailable=(False, "alert storage is unavailable"),
        write_failed=(False, "alert storage is unavailable"),
        remote_lock_key=STORE_KEY,
    )
    if not isinstance(outcome, dict):
        return outcome
    if not outcome["send_now"]:
        return True, "confirmation email already sent recently; try again later"
    send_record = outcome["record"]
    success, error = _send_confirmation(send_record, base_url)
    if not success:
        mode = outcome.get("mode")
        previous = outcome.get("previous")
        if mode == "pending":
            pending_token = send_record["token"]
            prior = previous or {}

            def rollback(current):
                changed = False
                for item in current:
                    if (item.get("email") != email
                            or item.get("pending_token") != pending_token):
                        continue
                    changed = True
                    for field in (
                        "pending_token", "pending_target", "pending_region",
                        "pending_slug", "confirmation_sent_at",
                        "confirmation_sends",
                    ):
                        if field in prior:
                            item[field] = prior[field]
                        else:
                            item.pop(field, None)
                if not changed:
                    return None, None
                return None, current
        else:
            token = send_record["token"]
            fields = (
                "target", "region", "slug", "token", "confirmed",
                "confirmed_at", "last_sent", "confirmation_sent_at",
                "confirmation_sends", "created_at",
            )

            def rollback(current):
                changed = False
                kept = []
                for item in current:
                    if item.get("token") != token:
                        kept.append(item)
                        continue
                    changed = True
                    if mode == "new" or previous is None:
                        continue
                    for field in fields:
                        if field in previous:
                            value = previous[field]
                            item[field] = list(value) if isinstance(value, list) else value
                        else:
                            item.pop(field, None)
                    kept.append(item)
                if not changed:
                    return None, None
                return None, kept

        try:
            optimistic_update(
                _load_all, _save_checked, rollback, _MUTATION_LOCK,
                unavailable=None, write_failed=None,
                remote_lock_key=STORE_KEY,
            )
        except Exception:
            pass
        return False, error
    return True, "check your inbox for the confirmation email"


def _match_record_token(record, token):
    return bool(
        _token_equal(record.get("token"), token)
        or _token_equal(record.get("pending_token"), token)
    )


def lookup(token):
    """Return the matching record without changing anything."""
    token = str(token or "")
    digest_base = token[7:] if token.startswith("digest:") else None
    records = _load_all()
    if records is None:
        return STORAGE_ERROR
    if digest_base is not None:
        return next(
            (r for r in records if _token_equal(r.get("token"), digest_base)),
            None,
        )
    return next(
        (r for r in records if _match_record_token(r, token)), None
    )


def confirm(token):
    token = str(token or "")

    def mutate(records):
        now = time.time()
        record = next(
            (r for r in records if _token_equal(r.get("token"), token)), None
        )
        if record is not None:
            if record.get("pending_token"):
                # Confirming the original link should not silently apply a
                # different pending target; just ensure the alert is active.
                pass
            record["confirmed"] = True
            record["confirmed_at"] = now
            return record, records
        pending = next(
            (r for r in records if _token_equal(r.get("pending_token"), token)),
            None,
        )
        if not pending:
            return None, None
        if pending.get("pending_target") is not None:
            pending["target"] = pending["pending_target"]
        if pending.get("pending_region"):
            pending["region"] = pending["pending_region"]
        if pending.get("pending_slug") is not None:
            pending["slug"] = pending["pending_slug"]
        pending["confirmed"] = True
        pending["confirmed_at"] = now
        for field in ("pending_token", "pending_target", "pending_region", "pending_slug"):
            pending.pop(field, None)
        return pending, records

    return optimistic_update(
        _load_all, _save_checked, mutate, _MUTATION_LOCK,
        unavailable=STORAGE_ERROR, write_failed=STORAGE_ERROR,
        remote_lock_key=STORE_KEY,
    )


def unsubscribe(token):
    token = str(token or "")
    digest = token.startswith("digest:")
    base = token[7:] if digest else token

    def mutate(records):
        if digest:
            target = next(
                (r for r in records if _token_equal(r.get("token"), base)),
                None,
            )
            if not target:
                return False, None
            email = target.get("email")
            kept = [r for r in records if r.get("email") != email]
            if len(kept) == len(records):
                return False, None
            return True, kept
        kept = [r for r in records if not _match_record_token(r, base)]
        if len(kept) == len(records):
            return False, None
        return True, kept

    return optimistic_update(
        _load_all, _save_checked, mutate, _MUTATION_LOCK,
        unavailable=None, write_failed=None,
        remote_lock_key=STORE_KEY,
    )


def _send_digest(email, hits, base_url):
    root = (base_url or BASE_URL or "").rstrip("/")
    subject = f"{len(hits)} PC part price alert{'s' if len(hits) != 1 else ''} this week"
    text_lines = []
    html_items = []
    for record, price in hits:
        region = _region_for(record)
        prefix = _region_prefix(region)
        link = f"{root}{prefix}/part/{record['cat']}/{record.get('slug') or ''}"
        manage = _manage_url(base_url, record["token"], region)
        price_text = _money(region, price)
        target_text = _money(region, record["target"])
        text_lines.append(
            f"{record['name']} is now {price_text} (target {target_text}).\n"
            f"{link}\nManage: {manage}"
        )
        html_items.append(
            f"<li><a href=\"{html.escape(link)}\">{html.escape(record['name'])}</a> "
            f"is now <strong>{html.escape(price_text)}</strong> "
            f"(target {html.escape(target_text)}). "
            f"<a href=\"{html.escape(manage)}\">Manage</a></li>"
        )
    text = "\n\n".join(text_lines) + "\n\nManage your alerts from the links above."
    body = (
        "<p>Your price alerts hit their targets this week:</p><ul>"
        + "".join(html_items)
        + "</ul><p class=\"small\">Manage or unsubscribe from each alert using its link.</p>"
    )
    first_region = _region_for(hits[0][0])
    # ``digest:`` marks the token as an address-wide one-click unsubscribe.
    token = "digest:" + hits[0][0]["token"]
    return _send_with_region(
        email, subject, body, text, token, base_url, region=first_region,
    )


def digest(price_lookup, base_url, now=None):
    """Send at most one weekly summary email per address."""
    today = date.today().isoformat() if now is None else date.fromtimestamp(now).isoformat()
    checked = sent = failed = 0
    if not _RUN_LOCK.acquire(blocking=False):
        return {"checked": 0, "sent": 0, "failed": 0,
                "storage": storage_label(), "error": "alert digest already running"}
    try:
        records = _load_all()
        if records is None:
            return {"checked": 0, "sent": 0, "failed": 0,
                    "storage": storage_label(),
                    "error": "alert storage is unavailable"}
        suppressed = _suppressed_emails()
        if suppressed is None:
            return {"checked": 0, "sent": 0, "failed": 0,
                    "storage": storage_label(),
                    "error": "alert suppression store is unavailable"}
        work = [dict(record) for record in records]
        groups = {}
        for record in work:
            if not record.get("confirmed"):
                continue
            email = str(record.get("email") or "").strip().lower()
            if email in suppressed:
                continue
            checked += 1
            target_price = _finite(record.get("target"))
            if target_price is None or target_price <= 0:
                continue
            try:
                price = price_lookup(
                    record.get("cat"), record.get("name"),
                    record.get("region") or "us",
                )
            except Exception as exc:
                logger.warning("alert digest price lookup failed: %s", exc)
                continue
            price_number = _finite(price)
            if price_number is None or price_number > target_price:
                continue
            groups.setdefault(record.get("email"), []).append((record, price_number))
        for email, hits in groups.items():
            if all(record.get("last_digest") == today for record, _ in hits):
                continue
            try:
                success, _ = _send_digest(email, hits, base_url)
            except Exception as exc:
                logger.warning("alert digest send failed: %s", exc)
                success = False
            if not success:
                failed += 1
                continue
            sent += 1

            def mark_digest(current):
                changed = False
                for record in current:
                    if record.get("email") == email:
                        record["last_digest"] = today
                        changed = True
                if not changed:
                    return True, None
                return True, current

            if not optimistic_update(
                _load_all, _save_checked, mark_digest, _MUTATION_LOCK,
                unavailable=False, write_failed=False,
                remote_lock_key=STORE_KEY,
            ):
                failed += 1
    finally:
        _RUN_LOCK.release()
    return {"checked": checked, "sent": sent, "failed": failed,
            "storage": storage_label()}


def run(price_lookup, base_url):
    """Return (checked, sent, failed). One alert email per part per day."""
    today = date.today().isoformat()
    checked = sent = failed = 0
    if not _RUN_LOCK.acquire(blocking=False):
        return {"checked": 0, "sent": 0, "failed": 0,
                "storage": storage_label(), "error": "alert run already in progress"}
    try:
        records = _load_all()
        if records is None:
            return {"checked": 0, "sent": 0, "failed": 0,
                    "storage": storage_label(),
                    "error": "alert storage is unavailable"}
        suppressed = _suppressed_emails()
        if suppressed is None:
            return {"checked": 0, "sent": 0, "failed": 0,
                    "storage": storage_label(),
                    "error": "alert suppression store is unavailable"}
        work = [dict(record) for record in records]
        updates = {}
        for record in work:
            if not record.get("confirmed"):
                continue
            email = str(record.get("email") or "").strip().lower()
            if email in suppressed:
                continue
            checked += 1
            if record.get("last_sent") == today:
                continue
            target_price = _finite(record.get("target"))
            if target_price is None or target_price <= 0:
                continue
            try:
                price = price_lookup(
                    record.get("cat"), record.get("name"),
                    record.get("region") or "us",
                )
                price_number = _finite(price)
                if price_number is None or price_number > target_price:
                    continue
                success, _ = _send_alert(record, price_number, base_url)
            except Exception as exc:
                logger.warning("alert send failed: %s", exc)
                success = False
            if success:
                sent += 1
                updates[record.get("token")] = today
            else:
                failed += 1
        if updates:
            def mark_sent(current):
                changed = False
                for record in current:
                    if record.get("token") in updates:
                        record["last_sent"] = updates[record["token"]]
                        changed = True
                if not changed:
                    return True, None
                return True, current

            if not optimistic_update(
                _load_all, _save_checked, mark_sent, _MUTATION_LOCK,
                unavailable=False, write_failed=False,
                remote_lock_key=STORE_KEY,
            ):
                return {"checked": checked, "sent": sent,
                        "failed": failed + 1, "storage": storage_label(),
                        "error": "alert storage is unavailable"}
    finally:
        _RUN_LOCK.release()
    return {"checked": checked, "sent": sent, "failed": failed,
            "storage": storage_label()}
