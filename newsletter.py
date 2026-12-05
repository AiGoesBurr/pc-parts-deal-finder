"""Double opt-in weekly PC deal newsletter.

Storage uses Upstash when configured and a local JSON file otherwise. Delivery
uses the same Resend account as price alerts, but has its own subscriber list
and unsubscribe tokens.
"""

import html
import json
import os
import re
import secrets
import threading
import time
from datetime import date, timedelta
from urllib.parse import quote

import requests

from lib import redis as upstash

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


def _postal_address():
    return " ".join((os.environ.get("NEWSLETTER_POSTAL_ADDRESS") or "").split())


def _contact_email():
    return (os.environ.get("CONTACT_EMAIL") or "").strip()


def _postal_footer_html():
    address = _postal_address()
    contact = _contact_email()
    parts = []
    if address:
        parts.append(
            f"<p class=\"small\">PC Parts Deal Finder<br>{html.escape(address)}</p>"
        )
    if contact:
        parts.append(
            "<p class=\"small\">Contact: "
            f"<a href=\"mailto:{html.escape(contact)}\">{html.escape(contact)}</a></p>"
        )
    return "".join(parts)


def _postal_footer_text():
    address = _postal_address()
    contact = _contact_email()
    parts = ["PC Parts Deal Finder"]
    if address:
        parts.append(address)
    if contact:
        parts.append(f"Contact: {contact}")
    return "\n".join(parts)


def enabled():
    return bool(_resend_key() and _from_email())
MAX_RECORDS = 5000
UNCONFIRMED_TTL = 14 * 86400
_LOCK = threading.RLock()
logger = __import__("logging").getLogger(__name__)


def _load():
    if upstash.configured():
        try:
            data = upstash.get_json(STORE_KEY)
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
            if data is None:
                return []
        except Exception as exc:
            logger.warning("newsletter remote read failed: %s", exc)
    try:
        with open(STORE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return []


def _save(records):
    records = records[-MAX_RECORDS:]
    if upstash.configured():
        try:
            upstash.set_json(STORE_KEY, records)
            return
        except Exception as exc:
            logger.warning("newsletter remote write failed: %s", exc)
    os.makedirs(os.path.dirname(STORE_FILE), exist_ok=True)
    temporary = STORE_FILE + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(records, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, STORE_FILE)


def _header(value, limit=150):
    return " ".join(str(value or "").split())[:limit]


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
    now = time.time()
    with _LOCK:
        records = _load()
        records = [
            record for record in records
            if record.get("confirmed")
            or now - float(record.get("created_at") or 0) < UNCONFIRMED_TTL
        ]
        existing = next((r for r in records if r.get("email") == email), None)
        if existing and existing.get("confirmed"):
            return True
        if existing is None:
            if len(records) >= MAX_RECORDS:
                return False
            existing = {"email": email, "created_at": now}
            records.append(existing)
        existing["token"] = secrets.token_urlsafe(24)
        existing["confirmed"] = False
        _save(records)
    token = existing["token"]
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
        + _postal_footer_html()
    )
    text = text + "\n" + _postal_footer_text() + "\n"
    return _send_email(email, "Confirm the weekly PC deals email", body, text, token, base_url)


def lookup(token):
    token = str(token or "")
    if not token:
        return None
    with _LOCK:
        return next(
            (record for record in _load() if secrets.compare_digest(
                str(record.get("token") or ""), token
            )),
            None,
        )


def confirm(token):
    with _LOCK:
        records = _load()
        record = next(
            (r for r in records if secrets.compare_digest(
                str(r.get("token") or ""), str(token or "")
            )),
            None,
        )
        if not record:
            return None
        record["confirmed"] = True
        record["confirmed_at"] = time.time()
        _save(records)
        return record


def unsubscribe(token):
    with _LOCK:
        records = _load()
        kept = [
            record for record in records
            if not secrets.compare_digest(
                str(record.get("token") or ""), str(token or "")
            )
        ]
        if len(kept) == len(records):
            return False
        _save(kept)
        return True


def _weekly_body(deals, base_url, token):
    root = (base_url or _base_url() or "").rstrip("/")
    items = []
    text = []
    for deal in deals[:12]:
        title_text = str(deal.get("title") or "PC deal")
        title = html.escape(title_text)
        link = f"{root}/deals?q={quote(title_text, safe='')}"
        price = deal.get("price")
        price_text = f"${float(price):.2f}" if price else ""
        items.append(
            f"<li><a href=\"{html.escape(link)}\">{title}</a>"
            f"{' <strong>' + price_text + '</strong>' if price_text else ''}</li>"
        )
        text.append(f"{title_text} {price_text}\n{link}")
    unsubscribe = f"{root}/newsletter/unsubscribe?token={quote(str(token or ''), safe='')}"
    address = html.escape(_postal_address())
    contact = _contact_email()
    contact_html = (
        f"<p class=\"small\">Contact: <a href=\"mailto:{html.escape(contact)}\">"
        f"{html.escape(contact)}</a></p>"
        if contact else ""
    )
    body = (
        "<h1>This week's PC deals</h1><ul>" + "".join(items) + "</ul>"
        f"<p><a href=\"{html.escape(root + '/deals')}\">See all deals</a></p>"
        "<hr>"
        "<p><strong>Disclosure:</strong> We may earn a commission when you buy "
        "through links on this site, at no extra cost to you. This does not "
        "affect our rankings or deal inclusion.</p>"
        "<p>This email is a commercial message from PC Parts Deal Finder.</p>"
        "<p>You are receiving this because you confirmed the weekly PC deals "
        f"email. <a href=\"{html.escape(unsubscribe)}\">Unsubscribe</a>.</p>"
        f"<p class=\"small\">PC Parts Deal Finder<br>{address}</p>"
        + contact_html
    )
    text_footer = (
        "\n\nDisclosure: We may earn a commission when you buy through links "
        "on this site, at no extra cost to you. This does not affect our "
        "rankings or deal inclusion.\n\n"
        "This email is a commercial message from PC Parts Deal Finder.\n\n"
        "You are receiving this because you confirmed the weekly PC deals "
        f"email.\nUnsubscribe: {unsubscribe}\n\n"
        f"PC Parts Deal Finder\n{_postal_address()}"
    )
    if contact:
        text_footer += f"\nContact: {contact}"
    return body, "\n\n".join(text) + text_footer


def send_weekly(deals, base_url):
    today = date.today().isoformat()
    sent = failed = 0
    with _LOCK:
        records = _load()
        targets = [record for record in records if record.get("confirmed")]
        if targets and not _postal_address():
            logger.error(
                "newsletter send blocked: NEWSLETTER_POSTAL_ADDRESS is not configured"
            )
            return {
                "sent": 0,
                "failed": 0,
                "subscribers": len(targets),
                "error": "newsletter postal address is not configured",
            }
        for record in targets:
            if record.get("last_sent") and record["last_sent"] >= (
                date.today() - timedelta(days=6)
            ).isoformat():
                continue
            body, text = _weekly_body(deals, base_url, record.get("token"))
            if _send_email(
                record["email"], "This week's PC deals", body, text,
                record["token"], base_url,
            ):
                record["last_sent"] = today
                sent += 1
            else:
                failed += 1
        if sent:
            _save(records)
    return {"sent": sent, "failed": failed, "subscribers": len(targets)}
