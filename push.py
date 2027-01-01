"""Optional browser Web Push subscriptions.

Push is disabled unless VAPID keys and the pywebpush package are present. The
subscription store is a tiny JSON list in Upstash, matching the rest of the
app. Endpoints are validated before any outbound request is made.
"""

import hashlib
import ipaddress
import json
import logging
import os
import socket
import threading
import time
from datetime import date
from urllib.parse import urlsplit

import url_guard
from cache import REGION_CURRENCY
from lib import redis as upstash
from store_sync import optimistic_update

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
STORE_FILE = os.path.join(DATA_DIR, "push_subscriptions.json")
STORE_KEY = "pcparts:push_subscriptions"
MAX_RECORDS = 10000
MAX_PER_CLIENT = 10
# Browser push services only. Subdomains are allowed (for example WNS hosts).
PUSH_HOSTS = (
    "fcm.googleapis.com",
    "android.googleapis.com",
    "updates.push.services.mozilla.com",
    "push.services.mozilla.com",
    "notify.windows.com",
    "web.push.apple.com",
)
_LOCK = threading.RLock()  # legacy lock object; kept for compatibility/tests
_MUTATION_LOCK = threading.Lock()
_RUN_LOCK = threading.Lock()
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


def _load_strict():
    """Return subscriptions, or None when the store cannot be read safely."""
    if upstash.configured():
        try:
            data = upstash.get_json_strict(STORE_KEY)
        except Exception as exc:
            logger.warning("push store read failed: %s", exc)
            return None
        if data is None:
            return []
        if not isinstance(data, list):
            logger.warning(
                "push store has unexpected shape: %s", type(data).__name__
            )
            return None
        return [item for item in data if isinstance(item, dict)]
    try:
        with open(STORE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, list):
            logger.warning("push file has unexpected shape: %s", type(data).__name__)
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


def _resolve_host(host):
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        return []
    addresses = []
    for info in infos:
        address = info[4][0]
        if address not in addresses:
            addresses.append(address)
    return addresses


def _is_public_address(value):
    try:
        address = ipaddress.ip_address(str(value).split("%", 1)[0])
    except ValueError:
        return False
    if address.version == 6 and address.ipv4_mapped:
        address = address.ipv4_mapped
    if (
        address.is_multicast
        or address.is_reserved
        or address.is_unspecified
        or address.is_loopback
        or address.is_link_local
    ):
        return False
    return address.is_global


def _allowed_endpoint(value):
    """Return an allowlisted HTTPS push endpoint without resolving DNS."""
    endpoint = url_guard.normalize_http_url(
        value,
        allowed_hosts=PUSH_HOSTS,
        allowed_ports=(443,),
    )
    if not endpoint:
        return None
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or port not in (None, 443) or parts.fragment:
        return None
    return endpoint


def _validated_endpoint(value):
    """Return an allowlisted, publicly-routed HTTPS push endpoint or None."""
    endpoint = _allowed_endpoint(value)
    if not endpoint:
        return None
    addresses = _resolve_host(urlsplit(endpoint).hostname or "")
    if not addresses or not all(_is_public_address(address) for address in addresses):
        return None
    return endpoint


def _clean_subscription(raw):
    if not isinstance(raw, dict):
        return None
    endpoint = _validated_endpoint(raw.get("endpoint"))
    if not endpoint:
        return None
    keys = raw.get("keys") if isinstance(raw.get("keys"), dict) else {}
    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    if not (p256dh and auth) or len(p256dh) > 300 or len(auth) > 100:
        return None
    return {"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}}


def subscribe(raw, region="us", topics=None, client_key=None):
    subscription = _clean_subscription(raw)
    if not subscription:
        return False
    region = str(region or "us").lower()[:5]
    topics = [
        str(item).lower()[:30] for item in (topics or [])
        if str(item).strip()
    ][:12]
    client_hash = (
        hashlib.sha256(str(client_key).encode("utf-8")).hexdigest()[:32]
        if client_key else ""
    )
    now = time.time()

    def mutate(records):
        existing = next(
            (item for item in records if item.get("endpoint") == subscription["endpoint"]),
            None,
        )
        if not existing and client_hash:
            owned = sum(
                1 for item in records if item.get("client") == client_hash
            )
            if owned >= MAX_PER_CLIENT:
                return False, None
        record = existing or {"created_at": now}
        record.update({
            "endpoint": subscription["endpoint"],
            "keys": subscription["keys"],
            "region": region,
            "topics": topics,
            "updated_at": now,
        })
        if client_hash:
            record["client"] = client_hash
        if not existing:
            records.append(record)
        return True, records

    # None means the store could not be read/written; False means invalid
    # input or the per-client cap.
    return optimistic_update(
        _load_strict, _save, mutate, _MUTATION_LOCK,
        unavailable=None, write_failed=None,
        remote_lock_key=STORE_KEY,
    )


def unsubscribe(endpoint):
    """Remove an endpoint.

    Returns True when removed, False when it was not stored, and None when
    the store could not be read or written.
    """
    endpoint = str(endpoint or "").strip()
    if not endpoint:
        return False

    def mutate(records):
        kept = [item for item in records if item.get("endpoint") != endpoint]
        if len(kept) == len(records):
            return False, None
        return True, kept

    return optimistic_update(
        _load_strict, _save, mutate, _MUTATION_LOCK,
        unavailable=None, write_failed=None,
        remote_lock_key=STORE_KEY,
    )


def count():
    return len(_load())


def _safe_float(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return number if number == number else 0.0


def _record_region(record):
    region = str(record.get("region") or "us").strip().lower()
    return region if region in REGION_CURRENCY else "us"


def _record_topics(record):
    raw = record.get("topics")
    if not isinstance(raw, list):
        return []
    topics = []
    for item in raw:
        text = str(item or "").strip().lower()[:30]
        if text and text not in topics:
            topics.append(text)
    return topics[:12]


def _payload(deals, base_url, region="us", topics=None):
    deals = [deal for deal in (deals or []) if isinstance(deal, dict) and deal.get("title")]
    region = region if region in REGION_CURRENCY else "us"
    prefix = "" if region == "us" else "/" + region
    topics = [str(t).strip().lower() for t in (topics or []) if str(t).strip()]
    specific = [t for t in topics if t not in ("deals", "all", "any")]
    category_topics = [
        t for t in specific
        if t in {"cpu", "gpu", "memory", "storage", "psu", "motherboard",
                 "case", "cooler", "prebuilt", "monitor", "keyboard", "mouse",
                 "headphones", "network", "ups", "sound", "webcam", "speakers",
                 "external_storage", "router", "thermal_paste", "surge_protector"}
    ]
    if specific:
        filtered = [
            deal for deal in deals
            if str(deal.get("cat") or "").lower() in specific
        ]
        if filtered:
            deals = filtered
        elif specific:
            # The subscriber asked only for topics not present in this batch.
            return None
    if not deals:
        return None
    lines = []
    for deal in deals[:3]:
        price = deal.get("price")
        try:
            price_text = f"${float(price):.2f}" if price is not None else ""
        except (TypeError, ValueError):
            price_text = ""
        lines.append(" ".join(part for part in (price_text, str(deal.get("title") or "")) if part))
    body = "\n".join(lines)
    if len(category_topics) == 1:
        path = prefix + "/category/" + category_topics[0]
    else:
        path = prefix + "/deals"
    return {
        "title": "Today's PC deals" if region == "us" else f"Today's PC deals ({region.upper()})",
        "body": body[:220],
        "url": (base_url or "").rstrip("/") + path,
        "tag": "pcparts-deals" + ("" if region == "us" else "-" + region),
    }


def send(deals, base_url):
    if not enabled():
        return {"ok": False, "error": "push is not configured", "sent": 0, "failed": 0}
    if not _RUN_LOCK.acquire(blocking=False):
        return {
            "ok": False, "error": "push send already running",
            "sent": 0, "failed": 0, "removed": 0,
        }
    try:
        from pywebpush import WebPushException, webpush

        sent = failed = removed = 0
        removed_endpoints = set()
        removed_versions = {}
        updated = {}
        records = _load_strict()
        if records is None:
            return {
                "ok": False, "error": "push store is unavailable",
                "sent": 0, "failed": 0, "removed": 0,
            }
        today = date.today().isoformat()
        for record in records:
            original_endpoint = str(record.get("endpoint") or "")
            observed_ts = _safe_float(record.get("updated_at"))

            def mark_removed(*endpoints):
                for item in endpoints:
                    if item:
                        removed_endpoints.add(item)
                        removed_versions[item] = max(
                            removed_versions.get(item, 0.0), observed_ts
                        )

            endpoint = _allowed_endpoint(record.get("endpoint"))
            if not endpoint:
                removed += 1
                mark_removed(original_endpoint)
                continue
            addresses = _resolve_host(urlsplit(endpoint).hostname or "")
            if not addresses:
                failed += 1
                updated[endpoint] = dict(record, endpoint=endpoint)
                continue
            if not all(_is_public_address(address) for address in addresses):
                removed += 1
                mark_removed(original_endpoint, endpoint)
                continue
            region = _record_region(record)
            topics = _record_topics(record)
            payload = _payload(deals, base_url, region=region, topics=topics)
            if not payload:
                continue
            data = json.dumps(payload)
            marker = today + ":" + hashlib.sha256(data.encode("utf-8")).hexdigest()[:16]
            if record.get("last_sent") == marker:
                # Retry of the same batch: this subscription already received it.
                continue
            record = dict(record, endpoint=endpoint)
            try:
                webpush(
                    subscription_info={
                        "endpoint": endpoint,
                        "keys": record.get("keys") or {},
                    },
                    data=data,
                    vapid_private_key=_private_key(),
                    vapid_claims={"sub": _subject()},
                    timeout=12,
                )
                sent += 1
                updated[endpoint] = dict(record, last_sent=marker)
            except WebPushException as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status in (404, 410):
                    removed += 1
                    mark_removed(original_endpoint, endpoint)
                else:
                    failed += 1
                    updated[endpoint] = record
            except Exception as exc:
                failed += 1
                updated[endpoint] = record
                logger.warning("push send failed: %s", exc)

        if sent or failed or removed:
            def merge(current):
                merged = []
                for record in current:
                    endpoint = str(record.get("endpoint") or "")
                    current_ts = _safe_float(record.get("updated_at"))
                    if endpoint in removed_endpoints:
                        if current_ts <= removed_versions.get(endpoint, 0.0):
                            continue
                        # The browser re-subscribed with newer keys while the
                        # old endpoint was in flight; keep the fresh record.
                        merged.append(record)
                        continue
                    candidate = updated.get(endpoint)
                    if candidate is None:
                        merged.append(record)
                        continue
                    candidate_ts = _safe_float(candidate.get("updated_at"))
                    merged.append(record if current_ts > candidate_ts else candidate)
                return None, merged

            outcome = optimistic_update(
                _load_strict, _save, merge, _MUTATION_LOCK,
                unavailable={
                    "ok": False,
                    "error": "push send completed but the store is unreadable",
                    "sent": sent, "failed": failed, "removed": removed,
                },
                write_failed={
                    "ok": False,
                    "error": "push send completed but the store write failed",
                    "sent": sent, "failed": failed, "removed": removed,
                },
                remote_lock_key=STORE_KEY,
            )
            if outcome is not None:
                return outcome
        return {"ok": True, "sent": sent, "failed": failed, "removed": removed}
    finally:
        _RUN_LOCK.release()
