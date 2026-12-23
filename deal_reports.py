"""Moderation queue for user-reported deal problems.

Reports are small records containing the deal URL, title, source, a reason and
optional details. They are mirrored to Upstash when configured so they survive
a Render deploy; the local file is a development/fallback store.
"""

import json
import logging
import os
import secrets
import threading
import time

from lib import redis as upstash

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
STORE_FILE = os.path.join(DATA_DIR, "deal_reports.json")
STORE_KEY = "pcparts:deal_reports"
MAX_RECORDS = 500
TTL = 90 * 86400
DEDUPE_WINDOW = 24 * 3600
HIDDEN_KEY = "pcparts:hidden_deals"
FILTER_KEY = "pcparts:custom_deal_filters"
HIDDEN_FILE = os.path.join(DATA_DIR, "hidden_deals.json")
FILTER_FILE = os.path.join(DATA_DIR, "custom_deal_filters.json")
CACHE_SECONDS = 30
_LOCK = threading.RLock()
_HIDDEN_CACHE = {"at": 0.0, "links": set()}
_FILTER_CACHE = {"at": 0.0, "words": []}
logger = logging.getLogger(__name__)


def _load_list(key, path):
    """Return a list, or None when a configured store is unreadable."""
    if upstash.configured():
        try:
            data = upstash.get_json_strict(key)
        except Exception as exc:
            logger.warning("moderation list read failed: %s", exc)
            return None
        if data is None:
            return []
        if isinstance(data, list):
            return data
        logger.warning("moderation list has unexpected shape: %s", type(data).__name__)
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, list):
            return data
        logger.warning("moderation file has unexpected shape: %s", type(data).__name__)
        return None
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return None


def _save_list(key, path, values):
    """Persist a list. Return False when the configured store cannot be written."""
    if upstash.configured():
        try:
            upstash.set_json(key, values)
            return True
        except Exception as exc:
            logger.warning("moderation list write failed: %s", exc)
            return False
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temporary = path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(values, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        return True
    except OSError as exc:
        logger.warning("moderation list file write failed: %s", exc)
        return False


def hidden_links():
    now = time.time()
    with _LOCK:
        if now - _HIDDEN_CACHE["at"] < CACHE_SECONDS:
            return set(_HIDDEN_CACHE["links"])
        links = _load_list(HIDDEN_KEY, HIDDEN_FILE)
        if links is None:
            # Negative-cache the outage for the cache window so per-deal
            # filtering does not retry a down store for every row.
            _HIDDEN_CACHE["at"] = now
            return set(_HIDDEN_CACHE["links"])
        links = {str(link) for link in links if link}
        _HIDDEN_CACHE.update(at=now, links=links)
        return set(links)


def hide_link(link):
    link = str(link or "").strip()
    if not link:
        return False
    with _LOCK:
        links = _load_list(HIDDEN_KEY, HIDDEN_FILE)
        if links is None:
            return False
        links = [str(item) for item in links if item]
        if link not in links:
            links.append(link)
            if not _save_list(HIDDEN_KEY, HIDDEN_FILE, links[-500:]):
                return False
        _HIDDEN_CACHE.update(at=0.0, links=set(links))
    return True


def unhide_link(link):
    link = str(link or "").strip()
    with _LOCK:
        links = _load_list(HIDDEN_KEY, HIDDEN_FILE)
        if links is None:
            return False
        links = [str(item) for item in links if item != link]
        if not _save_list(HIDDEN_KEY, HIDDEN_FILE, links):
            return False
        _HIDDEN_CACHE.update(at=0.0, links=set(links))
    return True


def custom_filters():
    now = time.time()
    with _LOCK:
        if now - _FILTER_CACHE["at"] < CACHE_SECONDS:
            return list(_FILTER_CACHE["words"])
        words = _load_list(FILTER_KEY, FILTER_FILE)
        if words is None:
            _FILTER_CACHE["at"] = now
            return list(_FILTER_CACHE["words"])
        words = [
            " ".join(str(word).lower().split())[:80]
            for word in words
            if str(word).strip()
        ]
        _FILTER_CACHE.update(at=now, words=words[-100:])
        return list(words)


def add_filter(word):
    word = " ".join(str(word or "").lower().split())[:80]
    if not word:
        return False
    with _LOCK:
        loaded = _load_list(FILTER_KEY, FILTER_FILE)
        if loaded is None:
            return False
        words = [
            " ".join(str(item).lower().split())[:80]
            for item in loaded
            if str(item).strip()
        ]
        words = [item for item in words if item != word]
        words.append(word)
        if not _save_list(FILTER_KEY, FILTER_FILE, words[-100:]):
            return False
        _FILTER_CACHE.update(at=0.0, words=words[-100:])
    return True


def remove_filter(word):
    word = " ".join(str(word or "").lower().split())[:80]
    with _LOCK:
        loaded = _load_list(FILTER_KEY, FILTER_FILE)
        if loaded is None:
            return False
        words = [
            " ".join(str(item).lower().split())[:80]
            for item in loaded
            if str(item).strip() and " ".join(str(item).lower().split())[:80] != word
        ]
        if not _save_list(FILTER_KEY, FILTER_FILE, words):
            return False
        _FILTER_CACHE.update(at=0.0, words=words)
    return True


def matches_custom(text):
    low = str(text or "").lower()
    return any(word in low for word in custom_filters())


def _load():
    """Return reports, or None when a configured store is unreadable."""
    if upstash.configured():
        try:
            data = upstash.get_json_strict(STORE_KEY)
        except Exception as exc:
            logger.warning("deal report remote read failed: %s", exc)
            return None
        if data is None:
            return []
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        logger.warning("deal report store has unexpected shape: %s", type(data).__name__)
        return None
    try:
        with open(STORE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        logger.warning("deal report file has unexpected shape: %s", type(data).__name__)
        return None
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return None


def _write_file(records):
    os.makedirs(os.path.dirname(STORE_FILE), exist_ok=True)
    temporary = STORE_FILE + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(records, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, STORE_FILE)


def _save(records):
    """Persist reports. Return False when a configured write fails."""
    if upstash.configured():
        try:
            upstash.set_json(STORE_KEY, records)
            return True
        except Exception as exc:
            logger.warning("deal report remote write failed: %s", exc)
            return False
    try:
        _write_file(records)
        return True
    except OSError as exc:
        logger.warning("deal report file write failed: %s", exc)
        return False


def add(report, now=None):
    """Add a report, de-duplicating the same reason/link for 24 hours.

    Returns "added", "duplicate", or "unavailable" (store unreadable/write failed).
    """
    now = time.time() if now is None else now
    with _LOCK:
        records = _load()
        if records is None:
            return "unavailable"
        cutoff = now - TTL
        records = [
            item for item in records
            if float(item.get("at") or 0) >= cutoff
        ]
        duplicate = any(
            item.get("link") == report.get("link")
            and item.get("reason") == report.get("reason")
            and now - float(item.get("at") or 0) < DEDUPE_WINDOW
            for item in records
        )
        if duplicate:
            return "duplicate"
        records.append({
            **report,
            "id": secrets.token_hex(8),
            "status": "open",
            "at": now,
        })
        if not _save(records[-MAX_RECORDS:]):
            return "unavailable"
        return "added"


def resolve(report_id):
    report_id = str(report_id or "")
    with _LOCK:
        records = _load()
        if records is None:
            return False
        changed = False
        for record in records:
            if record.get("id") == report_id:
                record["status"] = "resolved"
                changed = True
        if changed:
            if not _save(records):
                return False
        return changed


def recent(limit=50, now=None, include_resolved=False):
    """Return the newest reports, oldest first within the requested window."""
    now = time.time() if now is None else now
    with _LOCK:
        records = _load()
    if records is None:
        return []
    records = [
        item for item in records
        if now - float(item.get("at") or 0) < TTL
        and (include_resolved or item.get("status") != "resolved")
    ]
    try:
        limit = max(1, min(200, int(limit)))
    except (TypeError, ValueError):
        limit = 50
    return records[-limit:]
