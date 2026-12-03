"""Small server-side price-alert service.

Storage is Upstash Redis when configured, with an atomic JSON file fallback for
local development. Email delivery uses Resend. The feature is opt-in:
ALERTS_ENABLED=1, RESEND_API_KEY and ALERT_FROM_EMAIL are required. On a public
deployment, configure Upstash as well so alerts survive a restart.
"""
import html
import json
import os
import re
import secrets
import threading
import time
from datetime import date

import requests

from lib import redis as upstash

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
_LOCK = threading.Lock()
_RUN_LOCK = threading.Lock()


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
        return
    os.makedirs(os.path.dirname(STORE_FILE), exist_ok=True)
    tmp = STORE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, STORE_FILE)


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


def _send_confirmation(record, base_url):
    name = html.escape(record["name"])
    confirm = _confirm_url(base_url, record["token"])
    subject = f"Confirm your price alert for {_header_text(record['name'])}"
    text = (
        f"Confirm your price alert for {record['name']} at {record['target']:.2f}.\n\n"
        f"{confirm}\n\n"
        f"If you did not request this, ignore this email.\n"
    )
    body = (
        f"<p>Confirm your price alert for <strong>{name}</strong> at "
        f"{record['target']:.2f}.</p>"
        f"<p><a href=\"{html.escape(confirm)}\">Confirm the alert</a></p>"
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
    subject = f"Price drop: {_header_text(record['name'])} is now {price:.2f}"
    text = (
        f"{record['name']} is now {price:.2f} (target {record['target']:.2f}).\n\n"
        f"{link}\n\nUnsubscribe: {unsub}\n"
    )
    body = (
        f"<p><strong>{name}</strong> is now <strong>{price:.2f}</strong> "
        f"(your target was {record['target']:.2f}).</p>"
        f"<p><a href=\"{html.escape(link)}\">View the part page</a></p>"
        f"<p><a href=\"{html.escape(unsub)}\">Unsubscribe</a></p>"
    )
    return _send(record["email"], subject, body, text, record["token"], base_url)


def subscribe(email, cat, name, target, region, slug, base_url):
    email = email.strip().lower()
    with _LOCK:
        records = _load_all()
        if records is None:
            return False, "alert storage is unavailable"
        now = time.time()
        records = [
            record for record in records
            if record.get("confirmed")
            or now - float(record.get("created_at") or 0) < UNCONFIRMED_TTL
        ]
        existing = next(
            (r for r in records if r.get("email") == email and r.get("cat") == cat and r.get("name") == name),
            None,
        )
        if existing:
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
                return False, "too many alerts for this email"
            if len(records) >= MAX_RECORDS:
                return False, "alert limit reached"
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
        last_sent_at = float(record.get("confirmation_sent_at") or 0)
        day_ago = now - 86400
        email_sends = [
            float(other.get("confirmation_sent_at") or 0)
            for other in records
            if other.get("email") == email
        ]
        email_sends = [sent_at for sent_at in email_sends if sent_at >= day_ago]
        email_allowed = (
            len(email_sends) < EMAIL_CONFIRMATIONS_PER_DAY
            and (not email_sends
                 or now - max(email_sends) >= EMAIL_CONFIRMATION_COOLDOWN)
        )
        try:
            _save_all(records)
        except Exception:
            return False, "alert storage is unavailable"
        if email_allowed and now - last_sent_at >= CONFIRMATION_COOLDOWN:
            success, error = _send_confirmation(record, base_url)
            if not success:
                return False, error
            record["confirmation_sent_at"] = now
            try:
                _save_all(records)
            except Exception:
                return False, "alert storage is unavailable"
        return True, "check your inbox for the confirmation email"


def lookup(token):
    """Return the matching record without changing anything."""
    with _LOCK:
        records = _load_all()
        if records is None:
            return STORAGE_ERROR
        return next(
            (r for r in records if _token_equal(r.get("token"), token)), None
        )


def confirm(token):
    with _LOCK:
        records = _load_all()
        if records is None:
            return STORAGE_ERROR
        record = next(
            (r for r in records if _token_equal(r.get("token"), token)), None
        )
        if not record:
            return None
        record["confirmed"] = True
        record["confirmed_at"] = time.time()
        try:
            _save_all(records)
        except Exception:
            return STORAGE_ERROR
        return record


def unsubscribe(token):
    with _LOCK:
        records = _load_all()
        if records is None:
            return None
        kept = [r for r in records if not _token_equal(r.get("token"), token)]
        if len(kept) == len(records):
            return False
        try:
            _save_all(kept)
        except Exception:
            return None
        return True


def run(price_lookup, base_url):
    """Return (checked, sent, failed). One alert email per part per day."""
    today = date.today().isoformat()
    checked = sent = failed = 0
    if not _RUN_LOCK.acquire(blocking=False):
        return {"checked": 0, "sent": 0, "failed": 0,
                "storage": storage_label(), "error": "alert run already in progress"}
    try:
        with _LOCK:
            records = _load_all()
            if records is None:
                return {"checked": 0, "sent": 0, "failed": 0,
                        "storage": storage_label(),
                        "error": "alert storage is unavailable"}
            work = [dict(record) for record in records]
        updates = {}
        for record in work:
            if not record.get("confirmed"):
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
            with _LOCK:
                current = _load_all()
                if current is None:
                    return {"checked": checked, "sent": sent,
                            "failed": failed + 1, "storage": storage_label(),
                            "error": "alert storage is unavailable"}
                changed = False
                for record in current:
                    if record.get("token") in updates:
                        record["last_sent"] = updates[record["token"]]
                        changed = True
                if changed:
                    try:
                        _save_all(current)
                    except Exception:
                        return {"checked": checked, "sent": sent,
                                "failed": failed + 1, "storage": storage_label(),
                                "error": "alert storage is unavailable"}
    finally:
        _RUN_LOCK.release()
    return {"checked": checked, "sent": sent, "failed": failed,
            "storage": storage_label()}
