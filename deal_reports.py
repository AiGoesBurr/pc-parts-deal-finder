"""Moderation queue for user-reported deal problems.

Reports are small records containing the deal URL, title, source, a reason and
optional details. They are mirrored to Upstash when configured so they survive
a Render deploy; the local file is a development/fallback store.
"""

import json
import logging
import os
import threading
import time

from lib import redis as upstash

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
STORE_FILE = os.path.join(DATA_DIR, "deal_reports.json")
STORE_KEY = "pcparts:deal_reports"
MAX_RECORDS = 500
TTL = 90 * 86400
DEDUPE_WINDOW = 24 * 3600
_LOCK = threading.Lock()
logger = logging.getLogger(__name__)


def _load():
    if upstash.configured():
        try:
            data = upstash.get_json(STORE_KEY)
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
            if data is None:
                return []
        except Exception as exc:
            logger.warning("deal report remote read failed: %s", exc)
    try:
        with open(STORE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return []
    return []


def _write_file(records):
    os.makedirs(os.path.dirname(STORE_FILE), exist_ok=True)
    temporary = STORE_FILE + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(records, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, STORE_FILE)


def _save(records):
    if upstash.configured():
        try:
            upstash.set_json(STORE_KEY, records)
            return
        except Exception as exc:
            logger.warning("deal report remote write failed: %s", exc)
    try:
        _write_file(records)
    except OSError as exc:
        logger.warning("deal report file write failed: %s", exc)


def add(report, now=None):
    """Add a report, de-duplicating the same reason/link for 24 hours."""
    now = time.time() if now is None else now
    with _LOCK:
        records = _load()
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
        if not duplicate:
            records.append({**report, "at": now})
            _save(records[-MAX_RECORDS:])
        return not duplicate


def recent(limit=50, now=None):
    """Return the newest reports, oldest first within the requested window."""
    now = time.time() if now is None else now
    with _LOCK:
        records = _load()
    records = [
        item for item in records
        if now - float(item.get("at") or 0) < TTL
    ]
    try:
        limit = max(1, min(200, int(limit)))
    except (TypeError, ValueError):
        limit = 50
    return records[-limit:]
