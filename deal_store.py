"""Small atomic store for the deal feed snapshot.

The parts cache lives in ``cache.py``; this module keeps the deal feed in the
same spirit so a restart can serve the last good snapshot instead of an empty
page. The payload is a dict with ``deals``, ``sources`` and timestamps.

On Render the container filesystem is ephemeral, so the same snapshot is also
mirrored to Upstash when it is configured. A deploy therefore loads the last
successful deal feed from Upstash instead of starting with an empty page.
"""

import base64
import gzip
import json
import logging
import os

from lib import redis as upstash

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
REMOTE_PREFIX = "pcparts:deals:"
logger = logging.getLogger(__name__)


def _path(region="us"):
    return os.path.join(DATA_DIR, f"deals_{region}.json.gz")


def _remote_key(region):
    return f"{REMOTE_PREFIX}{region}"


def _serialize(payload):
    raw = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return "gz:" + base64.b64encode(gzip.compress(raw, compresslevel=9)).decode("ascii")


def _deserialize(value):
    if not isinstance(value, str) or not value:
        return None
    if value.startswith("gz:"):
        try:
            raw = gzip.decompress(base64.b64decode(value[3:], validate=True))
        except (ValueError, TypeError):
            return None
    else:
        raw = value.encode("utf-8")
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _load_file(path):
    candidates = [path]
    if path.endswith(".gz"):
        candidates.append(path[:-3])
    for candidate in candidates:
        if not os.path.exists(candidate):
            continue
        try:
            if candidate.endswith(".gz"):
                with gzip.open(candidate, "rt", encoding="utf-8") as handle:
                    payload = json.load(handle)
            else:
                with open(candidate, "r", encoding="utf-8") as handle:
                    payload = json.load(handle)
        except Exception:
            continue
        if isinstance(payload, dict):
            return payload
    return {}


def _saved_at(payload):
    try:
        return float((payload or {}).get("_saved_at") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0.0


def load_with_status(region="us", path=None, remote=None):
    """Return (payload, remote_failed) preferring the newest valid snapshot.

    A remote read failure falls back to the local file, but a later successful
    read never lets an older remote snapshot roll back a newer local one.
    """
    use_remote = (path is None) if remote is None else bool(remote)
    local = _load_file(os.fspath(path) if path is not None else _path(region))
    remote_failed = False
    if use_remote and upstash.configured():
        try:
            raw = upstash.get(_remote_key(region))
            if raw:
                payload = _deserialize(raw)
                if payload is not None:
                    if _saved_at(payload) >= _saved_at(local):
                        return payload, False
                    return local, False
                logger.warning(
                    "deal snapshot remote value is unreadable; using local fallback"
                )
                remote_failed = True
        except Exception as exc:
            logger.warning("deal snapshot remote read failed: %s", exc)
            remote_failed = True
    return local, remote_failed


def load(region="us", path=None, remote=None):
    """Return the stored snapshot, or an empty dict when none is readable."""
    return load_with_status(region=region, path=path, remote=remote)[0]


def save(payload, region="us", path=None, remote=None):
    """Atomically write the snapshot to disk and mirror it to Upstash."""
    use_remote = (path is None) if remote is None else bool(remote)
    path = os.fspath(path) if path is not None else _path(region)
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    temporary = path + ".tmp"
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    with open(temporary, "wb") as handle:
        if path.endswith(".gz"):
            with gzip.GzipFile(fileobj=handle, mode="wb", compresslevel=9) as compressed:
                compressed.write(raw)
        else:
            handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    if use_remote and upstash.configured():
        try:
            upstash.set(_remote_key(region), _serialize(payload))
        except Exception as exc:
            logger.warning("deal snapshot remote write failed: %s", exc)
