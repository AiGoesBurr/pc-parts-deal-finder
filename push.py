"""Optional browser Web Push subscriptions.

Push is disabled unless VAPID keys and the pywebpush package are present. The
subscription store is a tiny JSON list in Upstash, matching the rest of the
app. Endpoints are validated before any outbound request is made.
"""

import json
import logging
import os
import threading
import time
from urllib.parse import urlsplit

from lib import redis as upstash

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
STORE_FILE = os.path.join(DATA_DIR, "push_subscriptions.json")
STORE_KEY = "pcparts:push_subscriptions"
MAX_RECORDS = 10000
_LOCK = threading.RLock()
logger = logging.getLogger(__name__)


def public_key():
    return (os.environ.get("VAPID_PUBLIC_KEY") or "").strip()


def _private_key():
    return (os.environ.get("VAPID_PRIVATE_KEY") or "").strip()


def _subject():
    return (os.environ.get("VAPID_SUBJECT") or "mailto:alerts@pc-parts-an-deals.foo").strip()


def enabled():
    if not (public_key() and _private_key()):
        return False
    try:
        import pywebpush  # noqa: F401
        import py_vapid  # noqa: F401
    except ImportError:
        return False
    return True


def _load():
    if upstash.configured():
        try:
            data = upstash.get_json(STORE_KEY)
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
            if data is None:
                return []
        except Exception as exc:
            logger.warning("push store read failed: %s", exc)
            return []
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
            return True
        except Exception as exc:
            logger.warning("push store write failed: %s", exc)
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
        logger.warning("push file write failed: %s", exc)
        return False


def _clean_subscription(raw):
    if not isinstance(raw, dict):
        return None
    endpoint = str(raw.get("endpoint") or "").strip()
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.netloc or len(endpoint) > 1200:
        return None
    keys = raw.get("keys") if isinstance(raw.get("keys"), dict) else {}
    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    if not (p256dh and auth) or len(p256dh) > 300 or len(auth) > 100:
        return None
    return {"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}}


def subscribe(raw, region="us", topics=None):
    subscription = _clean_subscription(raw)
    if not subscription:
        return False
    region = str(region or "us").lower()[:5]
    topics = [
        str(item).lower()[:30] for item in (topics or [])
        if str(item).strip()
    ][:12]
    now = time.time()
    with _LOCK:
        records = _load()
        existing = next(
            (item for item in records if item.get("endpoint") == subscription["endpoint"]),
            None,
        )
        record = existing or {"created_at": now}
        record.update({
            "endpoint": subscription["endpoint"],
            "keys": subscription["keys"],
            "region": region,
            "topics": topics,
            "updated_at": now,
        })
        if not existing:
            records.append(record)
        if not _save(records):
            return False
    return True


def unsubscribe(endpoint):
    endpoint = str(endpoint or "").strip()
    if not endpoint:
        return False
    with _LOCK:
        records = _load()
        kept = [item for item in records if item.get("endpoint") != endpoint]
        if len(kept) == len(records):
            return False
        _save(kept)
        return True


def count():
    return len(_load())


def _payload(deals, base_url):
    deals = [deal for deal in (deals or []) if isinstance(deal, dict) and deal.get("title")]
    if not deals:
        return None
    top = deals[0]
    lines = []
    for deal in deals[:3]:
        price = deal.get("price")
        price_text = f"${float(price):.2f}" if price else ""
        lines.append(" ".join(part for part in (price_text, str(deal.get("title") or "")) if part))
    body = "\n".join(lines)
    return {
        "title": "Today's PC deals",
        "body": body[:220],
        "url": (base_url or "").rstrip("/") + "/deals",
        "tag": "pcparts-deals",
    }


def send(deals, base_url):
    if not enabled():
        return {"ok": False, "error": "push is not configured", "sent": 0, "failed": 0}
    payload = _payload(deals, base_url)
    if not payload:
        return {"ok": True, "sent": 0, "failed": 0, "removed": 0}
    from pywebpush import WebPushException, webpush

    sent = failed = removed = 0
    with _LOCK:
        records = _load()
        kept = []
        for record in records:
            try:
                webpush(
                    subscription_info={
                        "endpoint": record.get("endpoint"),
                        "keys": record.get("keys") or {},
                    },
                    data=json.dumps(payload),
                    vapid_private_key=_private_key(),
                    vapid_claims={"sub": _subject()},
                    timeout=12,
                )
                sent += 1
                kept.append(record)
            except WebPushException as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status in (404, 410):
                    removed += 1
                else:
                    failed += 1
                    kept.append(record)
            except Exception as exc:
                failed += 1
                kept.append(record)
                logger.warning("push send failed: %s", exc)
        if sent or failed or removed:
            _save(kept)
    return {"ok": True, "sent": sent, "failed": failed, "removed": removed}
