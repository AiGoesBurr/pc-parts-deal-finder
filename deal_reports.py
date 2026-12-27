"""Moderation queue for user-reported deal problems.

Reports are small records containing the deal URL, title, source, a reason and
optional details. They are mirrored to Upstash when configured so they survive
a Render deploy; the local file is a development/fallback store.
"""

import hashlib
import json
import logging
import math
import os
import secrets
import threading
import time

from lib import redis as upstash
from store_sync import optimistic_update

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
_MUTATION_LOCK = threading.Lock()
_HIDDEN_MUTATION_LOCK = threading.Lock()
_FILTER_MUTATION_LOCK = threading.Lock()
_HIDDEN_CACHE = {
    "at": 0.0, "links": set(), "loaded": False, "refreshing": False,
    "generation": 0,
}
_FILTER_CACHE = {
    "at": 0.0, "words": [], "loaded": False, "refreshing": False,
    "generation": 0,
}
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
    """Return hidden links, last-known values during an outage, or None.

    ``None`` means no successful moderation read has ever completed and the
    store is currently unreadable; callers must fail closed rather than show
    potentially fraudulent links. At most one thread refreshes an expired
    snapshot while concurrent readers use the previous snapshot.
    """
    now = time.time()
    with _LOCK:
        cache = _HIDDEN_CACHE
        if now - cache.get("at", 0.0) < CACHE_SECONDS:
            return set(cache.get("links") or set()) if cache.get("loaded") else None
        if cache.get("refreshing"):
            return set(cache.get("links") or set()) if cache.get("loaded") else None
        cache["refreshing"] = True
        generation = cache.get("generation", 0)
    links = _load_list(HIDDEN_KEY, HIDDEN_FILE)
    with _LOCK:
        cache = _HIDDEN_CACHE
        cache["refreshing"] = False
        if cache.get("generation", 0) != generation:
            return (
                set(cache.get("links") or set())
                if cache.get("loaded") else None
            )
        cache["at"] = now
        cache["generation"] = generation + 1
        if links is None:
            # Negative-cache the outage for the cache window so per-deal
            # filtering does not retry a down store for every row.
            return (
                set(cache.get("links") or set())
                if cache.get("loaded") else None
            )
        links = {str(link) for link in links if link}
        cache.update(loaded=True, links=links)
        return set(links)


def hide_link(link):
    link = str(link or "").strip()
    if not link:
        return False

    def mutate(links):
        links = [str(item) for item in links if item]
        if link in links:
            return links, None
        links.append(link)
        return links, links[-500:]

    result = optimistic_update(
        lambda: _load_list(HIDDEN_KEY, HIDDEN_FILE),
        lambda values: _save_list(HIDDEN_KEY, HIDDEN_FILE, values),
        mutate, _HIDDEN_MUTATION_LOCK,
        unavailable=None, write_failed=None,
        remote_lock_key=HIDDEN_KEY,
    )
    if result is None:
        return False
    with _LOCK:
        _HIDDEN_CACHE.update(
            at=0.0, links=set(result), loaded=True,
            generation=_HIDDEN_CACHE.get("generation", 0) + 1,
        )
    return True


def unhide_link(link):
    link = str(link or "").strip()

    def mutate(links):
        links = [str(item) for item in links if item != link]
        return links, links

    result = optimistic_update(
        lambda: _load_list(HIDDEN_KEY, HIDDEN_FILE),
        lambda values: _save_list(HIDDEN_KEY, HIDDEN_FILE, values),
        mutate, _HIDDEN_MUTATION_LOCK,
        unavailable=None, write_failed=None,
        remote_lock_key=HIDDEN_KEY,
    )
    if result is None:
        return False
    with _LOCK:
        _HIDDEN_CACHE.update(
            at=0.0, links=set(result), loaded=True,
            generation=_HIDDEN_CACHE.get("generation", 0) + 1,
        )
    return True


def custom_filters():
    """Return custom filters, last-known values during an outage, or None."""
    now = time.time()
    with _LOCK:
        cache = _FILTER_CACHE
        if now - cache.get("at", 0.0) < CACHE_SECONDS:
            return list(cache.get("words") or []) if cache.get("loaded") else None
        if cache.get("refreshing"):
            return list(cache.get("words") or []) if cache.get("loaded") else None
        cache["refreshing"] = True
        generation = cache.get("generation", 0)
    words = _load_list(FILTER_KEY, FILTER_FILE)
    with _LOCK:
        cache = _FILTER_CACHE
        cache["refreshing"] = False
        if cache.get("generation", 0) != generation:
            return (
                list(cache.get("words") or [])
                if cache.get("loaded") else None
            )
        cache["at"] = now
        cache["generation"] = generation + 1
        if words is None:
            return (
                list(cache.get("words") or [])
                if cache.get("loaded") else None
            )
        words = [
            " ".join(str(word).lower().split())[:80]
            for word in words
            if str(word).strip()
        ]
        cache.update(loaded=True, words=words[-100:])
        return list(words)


def add_filter(word):
    word = " ".join(str(word or "").lower().split())[:80]
    if not word:
        return False

    def mutate(loaded):
        words = [
            " ".join(str(item).lower().split())[:80]
            for item in loaded
            if str(item).strip()
        ]
        words = [item for item in words if item != word]
        words.append(word)
        return words[-100:], words[-100:]

    result = optimistic_update(
        lambda: _load_list(FILTER_KEY, FILTER_FILE),
        lambda values: _save_list(FILTER_KEY, FILTER_FILE, values),
        mutate, _FILTER_MUTATION_LOCK,
        unavailable=None, write_failed=None,
        remote_lock_key=FILTER_KEY,
    )
    if result is None:
        return False
    with _LOCK:
        _FILTER_CACHE.update(
            at=0.0, words=result, loaded=True,
            generation=_FILTER_CACHE.get("generation", 0) + 1,
        )
    return True


def remove_filter(word):
    word = " ".join(str(word or "").lower().split())[:80]

    def mutate(loaded):
        words = [
            " ".join(str(item).lower().split())[:80]
            for item in loaded
            if str(item).strip() and " ".join(str(item).lower().split())[:80] != word
        ]
        return words, words

    result = optimistic_update(
        lambda: _load_list(FILTER_KEY, FILTER_FILE),
        lambda values: _save_list(FILTER_KEY, FILTER_FILE, values),
        mutate, _FILTER_MUTATION_LOCK,
        unavailable=None, write_failed=None,
        remote_lock_key=FILTER_KEY,
    )
    if result is None:
        return False
    with _LOCK:
        _FILTER_CACHE.update(
            at=0.0, words=result, loaded=True,
            generation=_FILTER_CACHE.get("generation", 0) + 1,
        )
    return True


def matches_custom(text):
    words = custom_filters()
    if words is None:
        # Fail closed: while moderation state has never been readable, do not
        # publish new deals that might match a custom blocklist.
        logger.warning("custom filters unavailable; treating deal as filtered")
        return True
    low = str(text or "").lower()
    return any(word in low for word in words)


def _safe_at(value):
    try:
        timestamp = float(value.get("at") or 0) if isinstance(value, dict) else 0.0
    except (TypeError, ValueError, OverflowError):
        return None
    return timestamp if math.isfinite(timestamp) else None


def _clean_record(value):
    if not isinstance(value, dict):
        return None
    timestamp = _safe_at(value)
    if timestamp is None:
        return None
    cleaned = dict(value)
    cleaned["at"] = timestamp
    cleaned["link"] = str(value.get("link") or "")[:2000]
    cleaned["title"] = str(value.get("title") or "")[:300]
    cleaned["source"] = str(value.get("source") or "")[:100]
    cleaned["reason"] = str(value.get("reason") or "other")[:40]
    cleaned["details"] = str(value.get("details") or "")[:500]
    if not isinstance(cleaned.get("id"), str) or not cleaned.get("id"):
        # Deterministic fallback id so repeated reads stay comparable during
        # optimistic-update conflict checks.
        seed = f"{cleaned['link']}|{cleaned['reason']}|{cleaned['at']}"
        cleaned["id"] = "auto-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    if not isinstance(cleaned.get("status"), str) or not cleaned.get("status"):
        cleaned["status"] = "open"
    return cleaned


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
            return [entry for item in data
                    for entry in (_clean_record(item),) if entry is not None]
        logger.warning("deal report store has unexpected shape: %s", type(data).__name__)
        return None
    try:
        with open(STORE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, list):
            return [entry for item in data
                    for entry in (_clean_record(item),) if entry is not None]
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

    def mutate(records):
        cutoff = now - TTL
        active = []
        for item in records:
            entry = _clean_record(item)
            if entry is not None and entry["at"] >= cutoff:
                active.append(entry)
        records = active
        duplicate = any(
            item.get("link") == report.get("link")
            and item.get("reason") == report.get("reason")
            and now - item["at"] < DEDUPE_WINDOW
            for item in records
        )
        if duplicate:
            return "duplicate", None
        records.append({
            **report,
            "id": secrets.token_hex(8),
            "status": "open",
            "at": now,
        })
        return "added", records[-MAX_RECORDS:]

    return optimistic_update(
        _load, _save, mutate, _MUTATION_LOCK,
        unavailable="unavailable", write_failed="unavailable",
        remote_lock_key=STORE_KEY,
    )


def resolve(report_id):
    report_id = str(report_id or "")

    def mutate(records):
        changed = False
        for record in records:
            if record.get("id") == report_id:
                record["status"] = "resolved"
                changed = True
        if not changed:
            return False, None
        return True, records

    return optimistic_update(
        _load, _save, mutate, _MUTATION_LOCK,
        unavailable=False, write_failed=False,
        remote_lock_key=STORE_KEY,
    )


def recent(limit=50, now=None, include_resolved=False):
    """Return the newest reports, oldest first within the requested window."""
    now = time.time() if now is None else now
    records = _load()
    if records is None:
        return []
    records = [
        item for item in records
        if _safe_at(item) is not None
        and now - _safe_at(item) < TTL
        and (include_resolved or item.get("status") != "resolved")
    ]
    try:
        limit = max(1, min(200, int(limit)))
    except (TypeError, ValueError):
        limit = 50
    return records[-limit:]
