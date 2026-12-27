"""Shared validation for external HTTP(S) URLs.

The standard library and requests disagree about some malformed URLs (for
example a backslash before an ``@``). Normalize with requests first and then
validate the exact URL that will be fetched, instead of validating a different
parse of the same string.
"""
from __future__ import annotations

from urllib.parse import urlsplit

import requests

DEFAULT_PORTS = (80, 443)


def normalize_http_url(value, allowed_hosts=None, allowed_ports=DEFAULT_PORTS,
                       allow_any_port=False):
    """Return a canonical http(s) URL, or None when it is not safe to use.

    ``allowed_hosts`` entries match the host itself or any subdomain of it.
    The raw string is rejected when it contains characters that parsers treat
    differently, then requests prepares the URL and the prepared form is what
    gets validated and returned.
    """
    raw = str(value or "").strip()
    if not raw or any(ch in raw for ch in "\\\x00\r\n\t "):
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in raw):
        return None
    try:
        prepared = requests.Request("GET", raw).prepare().url
        parts = urlsplit(prepared)
        port = parts.port
    except (requests.RequestException, ValueError):
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if parts.username or parts.password:
        return None
    effective_port = port or (443 if parts.scheme == "https" else 80)
    if not allow_any_port and effective_port not in allowed_ports:
        return None
    host = parts.hostname.lower().rstrip(".")
    if allowed_hosts:
        if not any(host == item.lower().rstrip(".") or
                   host.endswith("." + item.lower().rstrip("."))
                   for item in allowed_hosts):
            return None
    return prepared


def is_public_host(host, port=443):
    """True only when every DNS answer is a public unicast address."""
    try:
        from pinned_http import resolve_public_ips
        resolve_public_ips(str(host), int(port))
        return True
    except Exception:
        return False


def public_http_url(value, allowed_hosts=None, allowed_ports=DEFAULT_PORTS):
    """Return a normalized HTTP(S) URL whose host resolves only to public IPs."""
    normalized = normalize_http_url(
        value, allowed_hosts=allowed_hosts, allowed_ports=allowed_ports,
    )
    if not normalized:
        return None
    try:
        parts = urlsplit(normalized)
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None
    if not parts.hostname or not is_public_host(parts.hostname, port):
        return None
    return normalized
