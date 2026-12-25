"""Small concurrency helper for JSON list stores.

Upstash calls must not run under a module lock. Mutations read outside any
lock, apply the change to a private copy, and then commit with an optimistic
compare-and-retry: the stored list is re-read and only written when it still
matches the snapshot. Per-store commit state serializes in-process saves
without holding the caller's lock object while network I/O is in flight.
"""
import copy
import threading

_STATE_LOCK = threading.Lock()
_STATE_COND = threading.Condition(_STATE_LOCK)
_STATES = {}
_CONFLICT = object()


def _state_for(lock):
    with _STATE_LOCK:
        state = _STATES.get(lock)
        if state is None:
            state = {"version": 0, "saving": False}
            _STATES[lock] = state
        return state


def optimistic_update(load, save, mutate, lock, unavailable, write_failed,
                      attempts=5):
    """Run a compare-and-retry read/modify/write.

    ``load`` returns the stored records or ``None`` when storage is unreadable.
    ``save`` returns truthy on success (exceptions count as a failed save).
    ``mutate(records)`` returns ``(result, updated_records)``; returning
    ``updated_records`` as ``None`` means no write is needed and ``result`` is
    returned immediately.

    The supplied ``lock`` only identifies the store's in-process commit state;
    it is never acquired around ``load`` or ``save`` callbacks.
    """
    attempts = max(1, int(attempts))
    state = _state_for(lock)
    for _ in range(attempts):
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
    return write_failed
