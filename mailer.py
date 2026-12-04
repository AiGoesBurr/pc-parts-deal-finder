"""Minimal transactional email sender used by accounts and the newsletter."""

import html
import logging
import os

import requests

logger = logging.getLogger(__name__)


def _header(value, limit=150):
    return " ".join(str(value or "").split())[:limit]


def enabled():
    return bool(
        os.environ.get("RESEND_API_KEY")
        and os.environ.get("ALERT_FROM_EMAIL")
    )


def send(to_email, subject, html_body, text_body, headers=None):
    """Send one plain transactional email. Never raise into a request."""
    key = (os.environ.get("RESEND_API_KEY") or "").strip()
    sender = (os.environ.get("ALERT_FROM_EMAIL") or "").strip()
    if not (key and sender):
        return False
    message_headers = {}
    for name, value in (headers or {}).items():
        clean = _header(name, 80)
        if clean:
            message_headers[clean] = _header(value, 900)
    try:
        response = requests.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            json={
                "from": sender,
                "to": [str(to_email)],
                "subject": _header(subject),
                "html": html_body,
                "text": text_body,
                "headers": message_headers,
            },
            timeout=12,
        )
    except requests.RequestException as exc:
        logger.warning("email send failed: %s", exc)
        return False
    if response.status_code >= 400:
        logger.warning("email provider returned HTTP %s", response.status_code)
        return False
    return True


def escape(value):
    return html.escape(str(value or ""))
