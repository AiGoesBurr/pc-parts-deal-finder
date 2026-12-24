"""Small concurrency helper for JSON list stores.

Upstash calls must not hold the module lock, otherwise one slow request stalls
unrelated callers. Mutations still need serialization: read outside the lock,
apply the change to a private copy, then take a short commit lock that re-reads
the stored list and only writes when nobody changed it in the meantime. On a
conflict the whole mutation is retried from the fresh data.
"""
import copy


def optimistic_update(load, save, mutate, lock, unavailable, write_failed,
                      attempts=5):
    """Run a compare-and-retry read/modify/write.

    ``load`` returns the stored records or ``None`` when storage is unreadable.
    ``save`` returns truthy on success (exceptions count as a failed save).
    ``mutate(records)`` returns ``(result, updated_records)``; returning
    ``updated_records`` as ``None`` means no write is needed and ``result`` is
    returned immediately.
    """
    attempts = max(1, int(attempts))
    for _ in range(attempts):
        records = load()
        if records is None:
            return unavailable
        original = copy.deepcopy(records)
        result, updated = mutate(copy.deepcopy(original))
        if updated is None:
            return result
        with lock:
            current = load()
            if current is None:
                return unavailable
            if current != original:
                continue
            try:
                saved = save(updated)
            except Exception:
                saved = False
            if not saved:
                return write_failed
            return result
    return write_failed
