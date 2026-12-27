"""Minimal Upstash Redis REST client used by the Flask app.

The app runs on Render as a long-lived Python process, but the existing alert
store and background jobs are already HTTP based. Keeping this client on the
Upstash REST API avoids a second Redis protocol dependency and works from the
same runtime as the rest of the app.
"""
from __future__ import annotations

import json
import os
from urllib.parse import quote

import requests

TIMEOUT = 8


class RedisError(RuntimeError):
    """Raised when Upstash is not configured or returns an error."""


class StoreReadError(RedisError):
    """Raised when a configured store contains unreadable data."""


def _url():
    return (os.environ.get("UPSTASH_REDIS_REST_URL") or "").rstrip("/")


def _token():
    return os.environ.get("UPSTASH_REDIS_REST_TOKEN") or ""


def configured():
    return bool(_url() and _token())


def _request(method, path, **kwargs):
    url = _url()
    token = _token()
    if not (url and token):
        raise RedisError("Upstash Redis is not configured")
    headers = {"Authorization": f"Bearer {token}"}
    try:
        response = requests.request(
            method,
            f"{url}/{path}",
            headers=headers,
            timeout=TIMEOUT,
            **kwargs,
        )
    except requests.RequestException as exc:
        raise RedisError("Upstash request failed") from exc
    if response.status_code >= 400:
        raise RedisError(f"Upstash returned HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise RedisError("Upstash returned invalid JSON") from exc
    if isinstance(payload, dict) and payload.get("error"):
        raise RedisError(str(payload["error"]))
    return payload.get("result") if isinstance(payload, dict) else payload


def ping():
    return _request("GET", "ping")


def get(key):
    return _request("GET", f"get/{quote(str(key), safe='')}")


def set(key, value):
    return _request("POST", f"set/{quote(str(key), safe='')}", data=str(value))


def delete(key):
    return _request("GET", f"del/{quote(str(key), safe='')}")


def get_json(key):
    raw = get(key)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def get_json_strict(key):
    """Return parsed JSON, or None when the key is missing.

    A key that exists but cannot be parsed, is empty, or is JSON ``null``
    raises StoreReadError so callers do not mistake a corrupt store for an
    empty one and overwrite it.
    """
    raw = get(key)
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        raise StoreReadError(f"store {key} contains an empty value")
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise StoreReadError(f"store {key} contains invalid JSON") from exc
    if value is None:
        raise StoreReadError(f"store {key} contains JSON null")
    return value


def set_json(key, value):
    return set(key, json.dumps(value, ensure_ascii=False))


_RELEASE_LOCK_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] "
    "then return redis.call('del', KEYS[1]) else return 0 end"
)


def set_nx(key, value, ttl_seconds=15):
    """Atomically set ``key`` if absent with a TTL (distributed lock)."""
    ttl = max(1, int(ttl_seconds))
    path = (
        f"set/{quote(str(key), safe='')}/{quote(str(value), safe='')}"
        f"/NX/EX/{ttl}"
    )
    result = _request("POST", path)
    return result in ("OK", "ok", True)


def release_lock(key, value):
    """Delete a lock only when it still belongs to ``value``."""
    path = (
        f"eval/{quote(_RELEASE_LOCK_SCRIPT, safe='')}/1/"
        f"{quote(str(key), safe='')}/{quote(str(value), safe='')}"
    )
    try:
        _request("POST", path)
        return True
    except Exception:
        return False
