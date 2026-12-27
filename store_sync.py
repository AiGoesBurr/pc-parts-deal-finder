"""Small concurrency helper for JSON list stores.

Upstash calls must not run under a module lock. Mutations read outside any
lock, apply the change to a private copy, and then commit with an optimistic
compare-and-retry: the stored list is re-read and only written when it still
matches the snapshot. Per-store commit state serializes in-process saves
without holding the caller's lock object while network I/O is in flight.
"""
import copy
import os
import secrets
import threading
import time

from lib import redis as upstash

_STATE_LOCK = threading.Lock()
_STATE_COND = threading.Condition(_STATE_LOCK)
_STATES = {}
_CONFLICT = object()
_REMOTE_LOCK_PREFIX = "pcparts:lock:"
_REMOTE_LOCK_TTL = 20
_REMOTE_LOCK_WAIT = 10.0


def _remote_lock_enabled():
    # Unit tests stub ``configured()`` without credentials; only engage the
    # distributed lock when a real Upstash endpoint/token is configured.
    return bool(
        upstash.configured()
        and os.environ.get("UPSTASH_REDIS_REST_URL")
        and os.environ.get("UPSTASH_REDIS_REST_TOKEN")
    )


def _acquire_remote_lock(key):
    token = secrets.token_urlsafe(16)
    deadline = time.monotonic() + _REMOTE_LOCK_WAIT
    delay = 0.02
    while True:
        try:
            if upstash.set_nx(key, token, _REMOTE_LOCK_TTL):
                return token
        except Exception:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(delay, remaining))
        delay = min(delay * 1.5, 0.5)


def _release_remote_lock(key, token):
    try:
        upstash.release_lock(key, token)
    except Exception:
        pass


def _state_for(lock):
    with _STATE_LOCK:
        state = _STATES.get(lock)
        if state is None:
            state = {"version": 0, "saving": False}
            _STATES[lock] = state
        return state


def optimistic_update(load, save, mutate, lock, unavailable, write_failed,
                      attempts=100, remote_lock_key=None):
    """Run a compare-and-retry read/modify/write.

    ``load`` returns the stored records or ``None`` when storage is unreadable.
    ``save`` returns truthy on success (exceptions count as a failed save).
    ``mutate(records)`` returns ``(result, updated_records)``; returning
    ``updated_records`` as ``None`` means no write is needed and ``result`` is
    returned immediately.

    The supplied ``lock`` only identifies the store's in-process commit state;
    it is never acquired around ``load`` or ``save`` callbacks. When a real
    Upstash endpoint is configured, ``remote_lock_key`` also acquires a short
    distributed lock so separate processes cannot overwrite each other's
    mutations between the read and write.
    """
    attempts = max(1, int(attempts))
    state = _state_for(lock)
    for _ in range(attempts):
        remote_key = remote_token = None
        if remote_lock_key and _remote_lock_enabled():
            remote_key = _REMOTE_LOCK_PREFIX + str(remote_lock_key)
            remote_token = _acquire_remote_lock(remote_key)
            if remote_token is None:
                return write_failed
        try:
            with _STATE_LOCK:
                start_version = state["version"]
            records = load()
            if records is None:
                return unavailable
            original = copy.deepcopy(records)
            result, updated = mutate(copy.deepcopy(original))
            if updated is None:
                return result
            with _STATE_LOCK:
                while state["saving"]:
                    _STATE_COND.wait()
                if state["version"] != start_version:
                    continue
                state["saving"] = True
            outcome = _CONFLICT
            saved = False
            try:
                current = load()
                if current is None:
                    outcome = unavailable
                elif current != original:
                    outcome = _CONFLICT
                else:
                    try:
                        saved = bool(save(updated))
                    except Exception:
                        saved = False
                    outcome = result if saved else write_failed
            finally:
                with _STATE_LOCK:
                    if saved:
                        state["version"] += 1
                    state["saving"] = False
                    _STATE_COND.notify_all()
            if outcome is _CONFLICT:
                continue
            return outcome
        finally:
            if remote_token is not None:
                _release_remote_lock(remote_key, remote_token)
    return write_failed
