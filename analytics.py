"""Small privacy-friendly daily counters for product and search insights.

Only aggregate event names and short keys are stored (for example an outbound
retailer hostname or a zero-result search term). There is no per-user ID,
cookie or IP address in this data.
"""

import json
import logging
import os
import queue
import threading
import time
from datetime import date, timedelta

from lib import redis as upstash
from store_sync import optimistic_update

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
STORE_FILE = os.path.join(DATA_DIR, "analytics.json")
STORE_KEY = "pcparts:analytics"
RETENTION_DAYS = 30
MAX_KEYS = 200
_LOCK = threading.Lock()
_MUTATION_LOCK = threading.Lock()
_QUEUE = queue.Queue(maxsize=1000)
_WORKER = None
_WORKER_LOCK = threading.Lock()
logger = logging.getLogger(__name__)


def _load():
    """Return counters, or None when a configured store is unreadable."""
    if upstash.configured():
        try:
            data = upstash.get_json_strict(STORE_KEY)
        except Exception as exc:
            logger.warning("analytics remote read failed: %s", exc)
            return None
        if data is None:
            return {}
        if isinstance(data, dict):
            return data
        logger.warning("analytics store has unexpected shape: %s", type(data).__name__)
        return None
    try:
        with open(STORE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            return data
        logger.warning("analytics file has unexpected shape: %s", type(data).__name__)
        return None
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None


def _save(data):
    """Persist counters. Return False when a configured write fails."""
    if upstash.configured():
        try:
            upstash.set_json(STORE_KEY, data)
            return True
        except Exception as exc:
            logger.warning("analytics remote write failed: %s", exc)
            return False
    try:
        os.makedirs(os.path.dirname(STORE_FILE), exist_ok=True)
        temporary = STORE_FILE + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, STORE_FILE)
        return True
    except OSError as exc:
        logger.warning("analytics file write failed: %s", exc)
        return False


def track(event, key, now=None):
    """Increment one daily counter. Never let analytics break a request."""
    try:
        timestamp = time.time() if now is None else now
        day = date.fromtimestamp(timestamp).isoformat()
        event = str(event or "")[:40]
        key = " ".join(str(key or "").split())[:120] or "unknown"
        if not event:
            return
        cutoff = (date.fromtimestamp(timestamp) - timedelta(days=RETENTION_DAYS)).isoformat()

        def mutate(data):
            data = {name: value for name, value in data.items() if name >= cutoff}
            day_data = data.get(day)
            if not isinstance(day_data, dict):
                day_data = {}
                data[day] = day_data
            event_data = day_data.get(event)
            if not isinstance(event_data, dict):
                event_data = {}
                day_data[event] = event_data
            try:
                count = int(event_data.get(key) or 0)
            except (TypeError, ValueError):
                count = 0
            event_data[key] = count + 1
            if len(event_data) > MAX_KEYS:
                ordered = sorted(event_data.items(), key=lambda item: item[1], reverse=True)
                day_data[event] = dict(ordered[:MAX_KEYS])
            return None, data

        optimistic_update(
            _load, _save, mutate, _MUTATION_LOCK,
            unavailable=None, write_failed=None,
            remote_lock_key=STORE_KEY,
        )
    except Exception as exc:
        logger.warning("analytics track failed: %s", exc)


def _worker_loop():
    while True:
        event, key = _QUEUE.get()
        try:
            track(event, key)
        except Exception as exc:
            logger.warning("analytics queue write failed: %s", exc)
        finally:
            _QUEUE.task_done()


def track_async(event, key):
    """Queue a counter update so analytics never delays a request."""
    global _WORKER
    with _WORKER_LOCK:
        if _WORKER is None or not _WORKER.is_alive():
            _WORKER = threading.Thread(target=_worker_loop, daemon=True)
            _WORKER.start()
    try:
        _QUEUE.put_nowait((event, key))
    except queue.Full:
        pass


def summary(days=7, now=None):
    """Aggregate counters over the requested number of days."""
    try:
        days = max(1, min(RETENTION_DAYS, int(days)))
    except (TypeError, ValueError):
        days = 7
    timestamp = time.time() if now is None else now
    first = (date.fromtimestamp(timestamp) - timedelta(days=days - 1)).isoformat()
    data = _load()
    if data is None:
        logger.warning("analytics store is unreadable; returning empty summary")
        data = {}
    result = {}
    for day, day_data in data.items():
        if day < first or not isinstance(day_data, dict):
            continue
        for event, event_data in day_data.items():
            if not isinstance(event_data, dict):
                continue
            aggregate = result.setdefault(event, {})
            for key, count in event_data.items():
                try:
                    aggregate[key] = aggregate.get(key, 0) + int(count)
                except (TypeError, ValueError):
                    continue
    return {
        "days": days,
        "since": first,
        "events": {
            event: dict(sorted(values.items(), key=lambda item: item[1], reverse=True))
            for event, values in result.items()
        },
    }
