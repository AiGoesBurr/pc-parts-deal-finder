"""Double opt-in weekly PC deal newsletter.

Storage uses Upstash when configured and a local JSON file otherwise. Delivery
uses the same Resend account as price alerts, but has its own subscriber list
and unsubscribe tokens.
"""

import html
import json
import math
import os
import re
import secrets
import threading
import time
from datetime import date, timedelta

import requests

import alerts as alert_suppression
from lib import redis as upstash
from store_sync import optimistic_update

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
STORE_FILE = os.path.join(DATA_DIR, "newsletter.json")
STORE_KEY = "pcparts:newsletter"
RESEND_KEY = os.environ.get("RESEND_API_KEY")
FROM_EMAIL = os.environ.get("ALERT_FROM_EMAIL")
BASE_URL = (os.environ.get("SITE_URL") or os.environ.get("ALERT_BASE_URL") or "").rstrip("/")


def _resend_key():
    return os.environ.get("RESEND_API_KEY") or RESEND_KEY


def _from_email():
    return os.environ.get("ALERT_FROM_EMAIL") or FROM_EMAIL


def _base_url():
    return (
        os.environ.get("SITE_URL")
        or os.environ.get("ALERT_BASE_URL")
        or BASE_URL
        or ""
    ).rstrip("/")


def enabled():
    return bool(_resend_key() and _from_email())
MAX_RECORDS = 5000
UNCONFIRMED_TTL = 14 * 86400
EMAIL_CONFIRMATION_COOLDOWN = 5 * 60
EMAIL_CONFIRMATIONS_PER_DAY = 20
MAX_CONFIRMATION_SENDS = 20
NEWSLETTER_POSTAL_ADDRESS = os.environ.get("NEWSLETTER_POSTAL_ADDRESS", "")
_LOCK = threading.RLock()  # legacy lock object; kept for compatibility/tests
_MUTATION_LOCK = threading.Lock()
_RUN_LOCK = threading.Lock()
STORAGE_ERROR = object()
logger = __import__("logging").getLogger(__name__)


def _postal_address():
    return " ".join((
        os.environ.get("NEWSLETTER_POSTAL_ADDRESS")
        or NEWSLETTER_POSTAL_ADDRESS
        or "PC Parts Deal Finder (postal address not configured)"
    ).split())[:300]


def _load_strict():
    """Return subscribers, or None when the store cannot be read safely."""
    if upstash.configured():
        try:
            data = upstash.get_json_strict(STORE_KEY)
        except Exception as exc:
            logger.warning("newsletter remote read failed: %s", exc)
            return None
        if data is None:
            return []
        if not isinstance(data, list):
            logger.warning(
                "newsletter store has unexpected shape: %s", type(data).__name__
            )
            return None
        return [item for item in data if isinstance(item, dict)]
    try:
        with open(STORE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, list):
            logger.warning(
                "newsletter file has unexpected shape: %s", type(data).__name__
            )
            return None
        return [item for item in data if isinstance(item, dict)]
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return None


def _load():
    return _load_strict() or []


def _save(records):
    records = records[-MAX_RECORDS:]
    if upstash.configured():
        try:
            upstash.set_json(STORE_KEY, records)
            return True
        except Exception as exc:
            logger.warning("newsletter remote write failed: %s", exc)
            return False
    try:
        os.makedirs(os.path.dirname(STORE_FILE), exist_ok=True)
        temporary = STORE_FILE + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(records, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, STORE_FILE)
        return True
    except OSError as exc:
        logger.warning("newsletter file write failed: %s", exc)
        return False


def _header(value, limit=150):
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


def _send_email(to_email, subject, html_body, text_body, token, base_url=None):
    resend_key = _resend_key()
    from_email = _from_email()
    if not (resend_key and from_email):
        return False
    root = (base_url or _base_url() or "").rstrip("/")
    try:
        response = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
            json={
                "from": from_email,
                "to": [to_email],
                "subject": _header(subject),
                "html": html_body,
                "text": text_body,
                "headers": {
                    "List-Unsubscribe": f"<{root}/newsletter/unsubscribe?token={token}>",
                    "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
                },
            },
            timeout=12,
        )
    except requests.RequestException:
        return False
    return response.status_code < 400


def subscribe(email, base_url):
    email = str(email or "").strip().lower()
    if alert_suppression.is_suppressed(email):
        return False
    now = time.time()

    def mutate(records):
        active = []
        for record in records:
            if not isinstance(record, dict):
                continue
            try:
                created_at = float(record.get("created_at") or 0)
            except (TypeError, ValueError, OverflowError):
                created_at = 0.0
            if record.get("confirmed") or now - created_at < UNCONFIRMED_TTL:
                active.append(record)
        records = active
        existing = next((r for r in records if r.get("email") == email), None)
        if existing and existing.get("confirmed"):
            return True, None
        day_ago = now - 86400
        sends = []
        if existing:
            raw_sends = existing.get("confirmation_sends")
            if not isinstance(raw_sends, list):
                raw_sends = []
            for value in raw_sends:
                try:
                    sent_at = float(value)
                except (TypeError, ValueError, OverflowError):
                    continue
                if math.isfinite(sent_at) and sent_at >= day_ago:
                    sends.append(sent_at)
            legacy = existing.get("confirmation_sent_at")
            if legacy is not None:
                try:
                    sent_at = float(legacy)
                except (TypeError, ValueError, OverflowError):
                    sent_at = 0.0
                if (math.isfinite(sent_at) and sent_at >= day_ago
                        and sent_at not in sends):
                    sends.append(sent_at)
            sends.sort()
        email_allowed = (
            len(sends) < EMAIL_CONFIRMATIONS_PER_DAY
            and (not sends or now - max(sends) >= EMAIL_CONFIRMATION_COOLDOWN)
        )
        if not email_allowed:
            return "throttled", None
        previous = None
        if existing is None:
            if len(records) >= MAX_RECORDS:
                return False, None
            existing = {"email": email, "created_at": now}
            records.append(existing)
        else:
            previous = dict(existing)
        existing["token"] = secrets.token_urlsafe(24)
        existing["confirmed"] = False
        existing["confirmation_sent_at"] = now
        existing["confirmation_sends"] = (sends + [now])[-MAX_CONFIRMATION_SENDS:]
        return {"token": existing["token"], "previous": previous}, records

    outcome = optimistic_update(
        _load_strict, _save, mutate, _MUTATION_LOCK,
        unavailable=False, write_failed=False,
        remote_lock_key=STORE_KEY,
    )
    if not isinstance(outcome, dict):
        return outcome
    token = outcome["token"]
    previous = outcome["previous"]
    confirm = f"{(base_url or _base_url() or '').rstrip('/')}/newsletter/confirm?token={token}"
    text = (
        "Confirm the weekly PC deals email.\n\n"
        f"{confirm}\n\n"
        "If you did not request this, ignore this email.\n"
    )
    body = (
        "<p>Confirm the weekly PC deals email.</p>"
        f"<p><a href=\"{html.escape(confirm)}\">Confirm the newsletter</a></p>"
        "<p class=\"small\">If you did not request this, ignore this email.</p>"
    )
    try:
        sent = bool(
            _send_email(
                email, "Confirm the weekly PC deals email",
                body, text, token, base_url,
            )
        )
    except Exception:
        sent = False
    if not sent:
        def rollback(records):
            restored = []
            changed = False
            for record in records:
                if (record.get("email") == email
                        and record.get("token") == token):
                    changed = True
                    if previous is not None:
                        restored.append(previous)
                else:
                    restored.append(record)
            if not changed:
                return None, None
            return None, restored

        try:
            optimistic_update(
                _load_strict, _save, rollback, _MUTATION_LOCK,
                unavailable=None, write_failed=None,
                remote_lock_key=STORE_KEY,
            )
        except Exception:
            pass
        return False
    return True


def lookup(token):
    token = str(token or "")
    if not token:
        return None
    records = _load_strict()
    if records is None:
        return STORAGE_ERROR
    return next(
        (record for record in records if _token_equal(
            record.get("token"), token
        )),
        None,
    )


def confirm(token):
    token = str(token or "")
    if not token:
        return None

    def mutate(records):
        record = next(
            (r for r in records if _token_equal(r.get("token"), token)),
            None,
        )
        if not record:
            return None, None
        record["confirmed"] = True
        record["confirmed_at"] = time.time()
        return record, records

    return optimistic_update(
        _load_strict, _save, mutate, _MUTATION_LOCK,
        unavailable=STORAGE_ERROR, write_failed=STORAGE_ERROR,
        remote_lock_key=STORE_KEY,
    )


def unsubscribe(token):
    token = str(token or "")
    if not token:
        return False

    def mutate(records):
        kept = [
            record for record in records
            if not _token_equal(record.get("token"), token)
        ]
        if len(kept) == len(records):
            return False, None
        return True, kept

    return optimistic_update(
        _load_strict, _save, mutate, _MUTATION_LOCK,
        unavailable=None, write_failed=None,
        remote_lock_key=STORE_KEY,
    )


def suppress(email, persist=True):
    """Remove an address from the newsletter after a bounce/complaint."""
    email = str(email or "").strip().lower()
    if not email:
        return True
    if persist and alert_suppression.suppress(email, reason="newsletter") is None:
        return False

    def mutate(records):
        kept = [
            record for record in records
            if str(record.get("email") or "").lower() != email
        ]
        if len(kept) == len(records):
            return True, None
        return True, kept

    return bool(optimistic_update(
        _load_strict, _save, mutate, _MUTATION_LOCK,
        unavailable=False, write_failed=False,
        remote_lock_key=STORE_KEY,
    ))


def _weekly_body(deals, base_url, token=None):
    root = (base_url or _base_url() or "").rstrip("/")
    postal = _postal_address()
    unsub = (
        f"{root}/newsletter/unsubscribe?token={token}"
        if token else root + "/newsletter"
    )
    items = []
    text = []
    for deal in deals[:12]:
        title = html.escape(str(deal.get("title") or "PC deal"))
        link = html.escape(str(deal.get("link") or root + "/deals"))
        price = deal.get("price")
        price_text = f"${float(price):.2f}" if price else ""
        items.append(
            f"<li><a href=\"{link}\">{title}</a>"
            f"{' <strong>' + price_text + '</strong>' if price_text else ''}</li>"
        )
        text.append(f"{deal.get('title') or 'PC deal'} {price_text}\n{deal.get('link') or ''}")
    body = (
        "<h1>This week's PC deals</h1><ul>" + "".join(items) + "</ul>"
        f"<p><a href=\"{html.escape(root + '/deals')}\">See all deals</a></p>"
        f"<p class=\"small\"><a href=\"{html.escape(unsub)}\">Unsubscribe</a>"
        " from the weekly PC deals email.</p>"
        f"<p class=\"small muted\">{html.escape(postal)}</p>"
    )
    footer = f"Unsubscribe: {unsub}\n\n{postal}"
    return body, "\n\n".join(text) + "\n\n" + footer


def send_weekly(deals, base_url):
    if not _RUN_LOCK.acquire(blocking=False):
        return {
            "sent": 0, "failed": 0, "subscribers": 0,
            "error": "newsletter send already running",
        }
    try:
        today = date.today().isoformat()
        cutoff = (date.today() - timedelta(days=6)).isoformat()
        suppressed = alert_suppression._suppressed_emails()
        if suppressed is None:
            return {
                "sent": 0, "failed": 0, "subscribers": 0,
                "error": "suppression store is unavailable",
            }
        claimed = []

        def claim(current):
            claimed.clear()
            seen = set()
            for record in current:
                if not isinstance(record, dict) or not record.get("confirmed"):
                    continue
                email = str(record.get("email") or "").strip().lower()
                token = record.get("token")
                if not email or not token or email in seen or email in suppressed:
                    continue
                last_sent = record.get("last_sent")
                if isinstance(last_sent, str) and last_sent >= cutoff:
                    continue
                seen.add(email)
                claimed.append((email, token, last_sent))
                record["last_sent"] = today
            if not claimed:
                return {"claimed": 0}, None
            return {"claimed": len(claimed)}, current

        outcome = optimistic_update(
            _load_strict, _save, claim, _MUTATION_LOCK,
            unavailable={
                "sent": 0, "failed": 0, "subscribers": 0,
                "error": "subscriber store is unavailable",
            },
            write_failed={
                "sent": 0, "failed": 0, "subscribers": 0,
                "error": "subscriber store write failed",
            },
            remote_lock_key=STORE_KEY,
        )
        if isinstance(outcome, dict) and outcome.get("error"):
            return outcome
        if not isinstance(outcome, dict) or not outcome.get("claimed"):
            return {"sent": 0, "failed": 0, "subscribers": 0}
        sent = failed = 0
        failed_claims = []
        for email, token, previous in claimed:
            try:
                body, text = _weekly_body(deals, base_url, token=token)
                ok = bool(_send_email(
                    email, "This week's PC deals", body, text, token, base_url
                ))
            except Exception as exc:
                logger.warning("weekly newsletter send failed for %s: %s", email, exc)
                ok = False
            if ok:
                sent += 1
            else:
                failed += 1
                failed_claims.append((email, token, previous))
        if failed_claims:
            failures = {
                (email.lower(), token): previous
                for email, token, previous in failed_claims
            }

            def release_failed(current):
                changed = False
                for record in current:
                    email = str(record.get("email") or "").strip().lower()
                    key = (email, record.get("token"))
                    if key not in failures:
                        continue
                    if record.get("last_sent") != today:
                        continue
                    previous = failures[key]
                    if previous in (None, ""):
                        record.pop("last_sent", None)
                    else:
                        record["last_sent"] = previous
                    changed = True
                if not changed:
                    return None, None
                return None, current

            optimistic_update(
                _load_strict, _save, release_failed, _MUTATION_LOCK,
                unavailable=None, write_failed=None,
                remote_lock_key=STORE_KEY,
            )
        return {"sent": sent, "failed": failed, "subscribers": len(claimed)}
    finally:
        _RUN_LOCK.release()
