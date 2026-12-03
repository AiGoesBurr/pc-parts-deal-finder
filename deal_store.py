"""Small atomic store for the deal feed snapshot.

The parts cache lives in ``cache.py``; this module keeps the deal feed in the
same spirit so a restart can serve the last good snapshot instead of an empty
page. The payload is a dict with ``deals``, ``sources`` and timestamps.
"""

import gzip
import json
import os

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")


def _path(region="us"):
    return os.path.join(DATA_DIR, f"deals_{region}.json.gz")


def load(region="us", path=None):
    """Return the stored snapshot, or an empty dict when none is readable."""
    path = os.fspath(path) if path is not None else _path(region)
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


def save(payload, region="us", path=None):
    """Atomically write the snapshot. Missing data directories are created."""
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
