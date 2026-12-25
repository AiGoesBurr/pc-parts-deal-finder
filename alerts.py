"""Small server-side price-alert service.

Storage is Upstash Redis when configured, with an atomic JSON file fallback for
local development. Email delivery uses Resend. The feature is opt-in:
ALERTS_ENABLED=1, RESEND_API_KEY and ALERT_FROM_EMAIL are required. On a public
deployment, configure Upstash as well so alerts survive a restart.
"""
import html
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import date

import requests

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


def _load_all():
    """Return the stored list, or None when storage cannot be read safely.

    A failed Upstash read must never be treated as an empty store; callers
    write the list back after subscribing and would otherwise erase every
    other alert.
    """
    if upstash.configured():
        try:
            raw = upstash.get(STORE_KEY)
            if not raw:
                return []
            data = json.loads(raw)
            if not isinstance(data, list):
                return None
            return [item for item in data if isinstance(item, dict)]
        except Exception:
            return None
    try:
        with open(STORE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
            if not isinstance(data, list):
                return None
            return [item for item in data if isinstance(item, dict)]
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


def _send(to_email, subject, html_body, text_body, token, base_url=None):
    if not (RESEND_KEY and FROM_EMAIL):
        return False, "email provider not configured"
    root = (base_url or BASE_URL or "").rstrip("/")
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
                    "List-Unsubscribe": f"<{root}/alerts/unsubscribe?token={token}>",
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


def _confirm_url(base_url, token):
    root = base_url or BASE_URL or ""
    return f"{root.rstrip('/')}/alerts/confirm?token={token}"


def _unsubscribe_url(base_url, token):
    root = base_url or BASE_URL or ""
    return f"{root.rstrip('/')}/alerts/unsubscribe?token={token}"


def _manage_url(base_url, token):
    root = base_url or BASE_URL or ""
    return f"{root.rstrip('/')}/alerts/manage?token={token}"


def _send_confirmation(record, base_url):
    name = html.escape(record["name"])
    confirm = _confirm_url(base_url, record["token"])
    manage = _manage_url(base_url, record["token"])
    subject = f"Confirm your price alert for {_header_text(record['name'])}"
    text = (
        f"Confirm your price alert for {record['name']} at {record['target']:.2f}.\n\n"
        f"{confirm}\n\n"
        f"Manage this alert later: {manage}\n\n"
        f"If you did not request this, ignore this email.\n"
    )
    body = (
        f"<p>Confirm your price alert for <strong>{name}</strong> at "
        f"{record['target']:.2f}.</p>"
        f"<p><a href=\"{html.escape(confirm)}\">Confirm the alert</a></p>"
        f"<p class=\"small\"><a href=\"{html.escape(manage)}\">Manage this alert</a></p>"
        f"<p>If you did not request this, ignore this email.</p>"
    )
    return _send(record["email"], subject, body, text, record["token"], base_url)


def _send_alert(record, price, base_url):
    name = html.escape(record["name"])
    root = (base_url or BASE_URL or "").rstrip("/")
    region = str(record.get("region") or "us").strip().lower()
    if not re.fullmatch(r"[a-z]{2}", region):
        region = "us"
    prefix = "" if region == "us" else "/" + region
    link = f"{root}{prefix}/part/{record['cat']}/{record.get('slug') or ''}"
    unsub = _unsubscribe_url(base_url, record["token"])
    manage = _manage_url(base_url, record["token"])
    subject = f"Price drop: {_header_text(record['name'])} is now {price:.2f}"
    text = (
        f"{record['name']} is now {price:.2f} (target {record['target']:.2f}).\n\n"
        f"{link}\n\nManage: {manage}\nUnsubscribe: {unsub}\n"
    )
    body = (
        f"<p><strong>{name}</strong> is now <strong>{price:.2f}</strong> "
        f"(your target was {record['target']:.2f}).</p>"
        f"<p><a href=\"{html.escape(link)}\">View the part page</a></p>"
        f"<p class=\"small\"><a href=\"{html.escape(manage)}\">Manage this alert</a> &middot; "
        f"<a href=\"{html.escape(unsub)}\">Unsubscribe</a></p>"
    )
    return _send(record["email"], subject, body, text, record["token"], base_url)


def subscribe(email, cat, name, target, region, slug, base_url):
    email = email.strip().lower()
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
            try:
                sent_at = float(other.get("confirmation_sent_at") or 0)
            except (TypeError, ValueError):
                sent_at = 0.0
            if sent_at >= day_ago:
                email_sends.append(sent_at)
        email_allowed = (
            len(email_sends) < EMAIL_CONFIRMATIONS_PER_DAY
            and (not email_sends
                 or now - max(email_sends) >= EMAIL_CONFIRMATION_COOLDOWN)
        )
        previous = None
        was_new = False
        if existing:
            last_sent_at = float(existing.get("confirmation_sent_at") or 0)
            send_now = email_allowed and now - last_sent_at >= CONFIRMATION_COOLDOWN
            if not send_now:
                # Do not mutate an existing alert (confirmed or unconfirmed)
                # when no confirmation email can be sent right now; keep the
                # previously emailed token valid.
                return (True, "confirmation email already sent recently; try again later"), None
            previous = dict(existing)
            if existing.get("confirmed"):
                # Changing the target of a confirmed alert must go through
                # double opt-in again, otherwise anyone could redirect another
                # subscriber's alerts by resubmitting their address.
                existing["confirmed"] = False
                existing["confirmed_at"] = None
                existing["last_sent"] = None
            existing.update({
                "target": target,
                "region": region,
                "slug": slug,
                "token": secrets.token_urlsafe(24),
            })
            record = existing
        else:
            if sum(1 for r in records if r.get("email") == email) >= MAX_PER_EMAIL:
                return (False, "too many alerts for this email"), None
            if len(records) >= MAX_RECORDS:
                return (False, "alert limit reached"), None
            token = secrets.token_urlsafe(24)
            record = {
                "token": token,
                "email": email,
                "cat": cat,
                "name": name,
                "slug": slug,
                "target": target,
                "region": region,
                "confirmed": False,
                "created_at": now,
                "last_sent": None,
            }
            records.append(record)
            was_new = True
            send_now = email_allowed
        if send_now:
            # Reserve the send in the stored record so concurrent resubmissions
            # respect the cooldown while the email is in flight.
            record["confirmation_sent_at"] = now
        return {
            "send_now": bool(send_now),
            "record": dict(record),
            "previous": previous,
            "was_new": was_new,
        }, records

    outcome = optimistic_update(
        _load_all, _save_checked, mutate, _MUTATION_LOCK,
        unavailable=(False, "alert storage is unavailable"),
        write_failed=(False, "alert storage is unavailable"),
    )
    if not isinstance(outcome, dict):
        return outcome
    send_now = outcome["send_now"]
    if not send_now:
        return True, "confirmation email already sent recently; try again later"
    send_record = outcome["record"]
    success, error = _send_confirmation(send_record, base_url)
    if not success:
        token = send_record["token"]
        previous = outcome["previous"]
        was_new = outcome["was_new"]

        def rollback(current):
            for index, item in enumerate(current):
                if item.get("token") != token:
                    continue
                if was_new:
                    current.pop(index)
                elif previous is not None:
                    current[index] = previous
                else:
                    current.pop(index)
                return None, current
            return None, None

        try:
            optimistic_update(
                _load_all, _save_checked, rollback, _MUTATION_LOCK,
                unavailable=None, write_failed=None,
            )
        except Exception:
            pass
        return False, error
    return True, "check your inbox for the confirmation email"


def lookup(token):
    """Return the matching record without changing anything."""
    records = _load_all()
    if records is None:
        return STORAGE_ERROR
    return next(
        (r for r in records if _token_equal(r.get("token"), token)), None
    )


def confirm(token):
    def mutate(records):
        record = next(
            (r for r in records if _token_equal(r.get("token"), token)), None
        )
        if not record:
            return None, None
        record["confirmed"] = True
        record["confirmed_at"] = time.time()
        return record, records

    return optimistic_update(
        _load_all, _save_checked, mutate, _MUTATION_LOCK,
        unavailable=STORAGE_ERROR, write_failed=STORAGE_ERROR,
    )


def unsubscribe(token):
    def mutate(records):
        kept = [r for r in records if not _token_equal(r.get("token"), token)]
        if len(kept) == len(records):
            return False, None
        return True, kept

    return optimistic_update(
        _load_all, _save_checked, mutate, _MUTATION_LOCK,
        unavailable=None, write_failed=None,
    )


def _send_digest(email, hits, base_url):
    root = (base_url or BASE_URL or "").rstrip("/")
    subject = f"{len(hits)} PC part price alert{'s' if len(hits) != 1 else ''} this week"
    text_lines = []
    html_items = []
    for record, price in hits:
        region = str(record.get("region") or "us").strip().lower()
        if not re.fullmatch(r"[a-z]{2}", region):
            region = "us"
        prefix = "" if region == "us" else "/" + region
        link = f"{root}{prefix}/part/{record['cat']}/{record.get('slug') or ''}"
        manage = _manage_url(base_url, record["token"])
        text_lines.append(
            f"{record['name']} is now {price:.2f} (target {record['target']:.2f}).\n"
            f"{link}\nManage: {manage}"
        )
        html_items.append(
            f"<li><a href=\"{html.escape(link)}\">{html.escape(record['name'])}</a> "
            f"is now <strong>{price:.2f}</strong> "
            f"(target {record['target']:.2f}). "
            f"<a href=\"{html.escape(manage)}\">Manage</a></li>"
        )
    text = "\n\n".join(text_lines) + "\n\nManage your alerts from the links above."
    body = (
        "<p>Your price alerts hit their targets this week:</p><ul>"
        + "".join(html_items)
        + "</ul><p class=\"small\">Manage or unsubscribe from each alert using its link.</p>"
    )
    return _send(email, subject, body, text, hits[0][0]["token"], base_url)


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
            price = price_lookup(
                record.get("cat"), record.get("name"),
                record.get("region") or "us",
            )
            if price is None or price > float(record.get("target") or 0):
                continue
            groups.setdefault(record.get("email"), []).append((record, price))
        for email, hits in groups.items():
            if all(record.get("last_digest") == today for record, _ in hits):
                continue
            success, _ = _send_digest(email, hits, base_url)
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
            price = price_lookup(
                record.get("cat"), record.get("name"),
                record.get("region") or "us",
            )
            if price is None or price > float(record.get("target") or 0):
                continue
            success, _ = _send_alert(record, price, base_url)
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
            ):
                return {"checked": checked, "sent": sent,
                        "failed": failed + 1, "storage": storage_label(),
                        "error": "alert storage is unavailable"}
    finally:
        _RUN_LOCK.release()
    return {"checked": checked, "sent": sent, "failed": failed,
            "storage": storage_label()}
