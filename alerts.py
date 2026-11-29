"""Small server-side price-alert service.

Storage is Upstash Redis when configured, with an atomic JSON file fallback for
local development. Email delivery uses Resend. The feature is opt-in:
ALERTS_ENABLED=1, RESEND_API_KEY and ALERT_FROM_EMAIL are required. On a public
deployment, configure Upstash as well so alerts survive a restart.
"""
import html
import json
import os
import secrets
import threading
import time
from datetime import date

import requests

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
STORE_FILE = os.path.join(DATA_DIR, "alerts.json")
UPSTASH_URL = (os.environ.get("UPSTASH_REDIS_REST_URL") or "").rstrip("/")
UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN")
RESEND_KEY = os.environ.get("RESEND_API_KEY")
FROM_EMAIL = os.environ.get("ALERT_FROM_EMAIL")
BASE_URL = (os.environ.get("ALERT_BASE_URL") or "").rstrip("/")
STORE_KEY = "pcparts:alerts"
_LOCK = threading.Lock()


def enabled():
    if os.environ.get("ALERTS_ENABLED") != "1":
        return False
    if not (RESEND_KEY and FROM_EMAIL):
        return False
    if os.environ.get("RENDER") and not (UPSTASH_URL and UPSTASH_TOKEN):
        return False
    return True


def storage_label():
    return "upstash" if (UPSTASH_URL and UPSTASH_TOKEN) else "file"


def _upstash(method, path, body=None):
    headers = {"Authorization": f"Bearer {UPSTASH_TOKEN}"}
    response = requests.request(
        method, f"{UPSTASH_URL}/{path}", headers=headers, data=body, timeout=8
    )
    response.raise_for_status()
    return response.json()


def _load_all():
    if UPSTASH_URL and UPSTASH_TOKEN:
        try:
            payload = _upstash("GET", f"get/{STORE_KEY}")
            raw = payload.get("result")
            if raw:
                data = json.loads(raw)
                return data if isinstance(data, list) else []
        except Exception:
            return []
        return []
    try:
        with open(STORE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
            return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save_all(records):
    raw = json.dumps(records, ensure_ascii=False)
    if UPSTASH_URL and UPSTASH_TOKEN:
        _upstash("POST", f"set/{STORE_KEY}", raw)
        return
    os.makedirs(os.path.dirname(STORE_FILE), exist_ok=True)
    tmp = STORE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, STORE_FILE)


def _send(to_email, subject, html_body, text_body, token, base_url=None):
    if not (RESEND_KEY and FROM_EMAIL):
        return False, "email provider not configured"
    root = (base_url or BASE_URL or "").rstrip("/")
    response = requests.post(
        "https://api.resend.com/emails",
        headers={"Authorization": f"Bearer {RESEND_KEY}", "Content-Type": "application/json"},
        json={
            "from": FROM_EMAIL,
            "to": [to_email],
            "subject": subject,
            "html": html_body,
            "text": text_body,
            "headers": {"List-Unsubscribe": f"<{root}/alerts/unsubscribe?token={token}>"},
        },
        timeout=12,
    )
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
    subject = f"Confirm your price alert for {record['name']}"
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
    link = f"{base_url.rstrip('/')}/part/{record['cat']}/{record.get('slug') or ''}"
    unsub = _unsubscribe_url(base_url, record["token"])
    subject = f"Price drop: {record['name']} is now {price:.2f}"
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
        existing = next(
            (r for r in records if r.get("email") == email and r.get("cat") == cat and r.get("name") == name),
            None,
        )
        if existing:
            existing.update({"target": target, "region": region, "slug": slug})
            record = existing
        else:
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
                "created_at": time.time(),
                "last_sent": None,
            }
            records.append(record)
        success, error = _send_confirmation(record, base_url)
        if not success:
            return False, error
        _save_all(records)
        return True, "confirmation email sent"


def confirm(token):
    with _LOCK:
        records = _load_all()
        record = next((r for r in records if r.get("token") == token), None)
        if not record:
            return None
        record["confirmed"] = True
        record["confirmed_at"] = time.time()
        _save_all(records)
        return record


def unsubscribe(token):
    with _LOCK:
        records = _load_all()
        kept = [r for r in records if r.get("token") != token]
        if len(kept) == len(records):
            return False
        _save_all(kept)
        return True


def run(price_lookup, base_url):
    """Return (checked, sent, failed). One alert email per part per day."""
    today = date.today().isoformat()
    checked = sent = failed = 0
    with _LOCK:
        records = _load_all()
        changed = False
        for record in records:
            if not record.get("confirmed"):
                continue
            checked += 1
            if record.get("last_sent") == today:
                continue
            price = price_lookup(record.get("cat"), record.get("name"), record.get("region") or "us")
            if price is None or price > float(record.get("target") or 0):
                continue
            success, _ = _send_alert(record, price, base_url)
            if success:
                record["last_sent"] = today
                sent += 1
                changed = True
            else:
                failed += 1
        if changed:
            _save_all(records)
    return {"checked": checked, "sent": sent, "failed": failed, "storage": storage_label()}
