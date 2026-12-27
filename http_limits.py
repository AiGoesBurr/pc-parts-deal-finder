"""Bounded response-body readers for scrapers and server-side fetches."""
from __future__ import annotations

DEFAULT_MAX_BYTES = 16 * 1024 * 1024


def _content_length(response):
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    try:
        value = headers.get("Content-Length")
    except Exception:
        return None
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError, OverflowError):
        return None


def read_bytes(response, max_bytes=DEFAULT_MAX_BYTES):
    """Read at most ``max_bytes`` from a requests-like response."""
    length = _content_length(response)
    if length is not None and length > max_bytes:
        raise ValueError(f"response body exceeds {max_bytes} bytes")
    iter_content = getattr(response, "iter_content", None)
    if callable(iter_content):
        chunks = []
        total = 0
        for chunk in iter_content(64 * 1024):
            if not chunk:
                continue
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"response body exceeds {max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)
    content = getattr(response, "content", None)
    if isinstance(content, bytes):
        raw = content
    elif content is not None:
        raw = str(content).encode("utf-8")
    else:
        raw = str(getattr(response, "text", "") or "").encode("utf-8")
    if len(raw) > max_bytes:
        raise ValueError(f"response body exceeds {max_bytes} bytes")
    return raw


def read_text(response, max_bytes=DEFAULT_MAX_BYTES):
    raw = read_bytes(response, max_bytes=max_bytes)
    encoding = getattr(response, "encoding", None)
    if not encoding:
        headers = getattr(response, "headers", None)
        try:
            encoding = headers.get_content_charset() if headers else None
        except Exception:
            encoding = None
    try:
        return raw.decode(encoding or "utf-8", errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def close_response(response):
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass
