"""Conservative outbound link checks for deal listings.

Retailers frequently block automated requests, so only 404/410 responses and
repeated connection failures are treated as dead. Everything else is recorded
as blocked/unknown and never hides a deal.
"""
from __future__ import annotations

import concurrent.futures
import ipaddress
import json
import math
import os
import socket
import ssl
import tempfile
import time
from urllib.parse import urljoin, urlsplit

import certifi
import urllib3

import url_guard

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36 "
    "pcparts-deal-finder/1.0"
)
DEAD_STATUSES = {404, 410}
BLOCKED_STATUSES = {401, 403, 405, 429}
MAX_CONSECUTIVE_ERRORS = 3
MAX_REDIRECTS = 5

_TLS_CONTEXT = ssl.create_default_context(cafile=certifi.where())
_TLS_CONTEXT.minimum_version = ssl.TLSVersion.TLSv1_2


class _UnsafeTarget(Exception):
    """Raised when a hostname does not resolve exclusively to public IPs."""


def link_key(link):
    try:
        parts = urlsplit(link or "")
    except ValueError:
        return (link or "").strip().lower()
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = (parts.path or "").rstrip("/").lower()
    return host + path


def _finite(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _clean_entry(value):
    """Return a safe link-health record, or None for malformed entries."""
    if not isinstance(value, dict):
        return None
    link = value.get("link")
    link = link if isinstance(link, str) else ""
    status = value.get("status")
    if status not in ("alive", "dead", "blocked", "unknown", "error"):
        status = "unknown"
    http_status = value.get("http_status")
    try:
        http_status = int(http_status) if http_status is not None else None
    except (TypeError, ValueError, OverflowError):
        http_status = None
    errors = value.get("errors")
    try:
        errors = max(0, int(errors or 0))
    except (TypeError, ValueError, OverflowError):
        errors = 0
    cleaned = dict(value)
    cleaned.update({
        "link": link,
        "status": status,
        "http_status": http_status,
        "checked_at": _finite(value.get("checked_at")),
        "last_ok": _finite(value.get("last_ok")),
        "first_dead": _finite(value.get("first_dead")),
        "errors": errors,
    })
    return cleaned


def load(path):
    """Return stored entries, ``{}`` for a missing file, or None when unreadable.

    A fresh checkout has no runtime link-health file yet; that is an empty
    initial state rather than corruption. A corrupt/unreadable file still
    returns None so the caller can retry instead of caching a false empty state.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    entries = {}
    for key, value in data.items():
        entry = _clean_entry(value)
        if entry is not None:
            entries[str(key)] = entry
    return entries


def save(path, entries):
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(entries, handle, indent=0, sort_keys=True)
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def _resolve_public_ips(host, port=443):
    """Resolve a hostname once and reject it unless every answer is public.

    The returned address is the only address the caller may connect to. That
    keeps a second DNS answer (rebinding) from redirecting the request to an
    internal host after validation.
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise _UnsafeTarget() from exc
    addresses = []
    for info in infos:
        address = str(info[4][0]).split("%", 1)[0]
        try:
            parsed = ipaddress.ip_address(address)
            if parsed.version == 6 and parsed.ipv4_mapped:
                parsed = parsed.ipv4_mapped
            if (
                parsed.is_multicast
                or parsed.is_reserved
                or parsed.is_unspecified
                or parsed.is_loopback
                or parsed.is_link_local
                or parsed.is_private
                or not parsed.is_global
            ):
                raise _UnsafeTarget()
        except ValueError as exc:
            raise _UnsafeTarget() from exc
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise _UnsafeTarget()
    return addresses


def _public_url(url):
    """Reject localhost/private addresses before any outbound request.

    Deal links come from public feeds, but a malicious post could point at a
    cloud metadata service or an internal host. Redirect targets are checked
    too, so an allowlisted-looking redirect cannot reach a private address.
    """
    url = url_guard.normalize_http_url(url)
    if not url:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    try:
        _resolve_public_ips(parts.hostname, parts.port or 443)
    except (_UnsafeTarget, ValueError):
        return False
    return True


def _pinned_get(url, timeout):
    """Fetch a URL by connecting to the already-validated IP, not a new DNS answer.

    TLS verification and SNI still use the original hostname, and the Host
    header is preserved, so this behaves like a normal request while removing
    the DNS-rebinding window between validation and connection.
    """
    parts = urlsplit(url)
    host = parts.hostname or ""
    scheme = parts.scheme
    port = parts.port or (443 if scheme == "https" else 80)
    addresses = _resolve_public_ips(host, port)
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    host_header = f"[{host}]" if ":" in host else host
    if port not in (80, 443):
        host_header += f":{port}"
    headers = {
        "Host": host_header,
        "User-Agent": USER_AGENT,
        "Accept": "text/html,*/*;q=0.8",
    }
    last_error = None
    # Prefer IPv4 for the common case, then fall back to the other validated
    # addresses if that connection fails.
    for address in sorted(addresses, key=lambda value: ":" in value):
        pool = None
        try:
            if scheme == "https":
                pool = urllib3.HTTPSConnectionPool(
                    address,
                    port=port,
                    timeout=timeout,
                    maxsize=1,
                    block=True,
                    retries=False,
                    ssl_context=_TLS_CONTEXT,
                    assert_hostname=host,
                    server_hostname=host,
                )
            else:
                pool = urllib3.HTTPConnectionPool(
                    address,
                    port=port,
                    timeout=timeout,
                    maxsize=1,
                    block=True,
                    retries=False,
                )
            response = pool.urlopen(
                "GET",
                target,
                headers=headers,
                redirect=False,
                retries=False,
                preload_content=False,
                timeout=urllib3.Timeout(connect=timeout, read=timeout),
            )
            try:
                return response.status, response.headers.get("Location")
            finally:
                response.release_conn()
                response.close()
        except (urllib3.exceptions.HTTPError, ssl.SSLError, OSError) as exc:
            last_error = exc
        finally:
            if pool is not None:
                pool.close()
    if last_error is not None:
        raise last_error
    raise _UnsafeTarget()


def _check_one(url, timeout):
    status = None
    url = url_guard.normalize_http_url(url)
    if not url or not _public_url(url):
        return "blocked", None
    try:
        for _ in range(MAX_REDIRECTS + 1):
            status, location = _pinned_get(url, timeout)
            if status in (301, 302, 303, 307, 308):
                if not location:
                    return "blocked", status
                url = url_guard.normalize_http_url(urljoin(url, location))
                if not url or not _public_url(url):
                    return "blocked", None
                continue
            break
        else:
            return "blocked", None
    except _UnsafeTarget:
        return "blocked", None
    except (urllib3.exceptions.HTTPError, ssl.SSLError, OSError, ValueError):
        return "error", None
    if status in DEAD_STATUSES:
        return "dead", status
    if status is not None and 200 <= status < 300:
        return "alive", status
    if status in BLOCKED_STATUSES:
        return "blocked", status
    return "unknown", status


def check_deals(deals, previous=None, limit=40, workers=6, timeout=8, now=None):
    """Check a bounded sample and return (entries, summary).

    Deals already checked most recently are skipped so repeated runs gradually
    cover the whole feed instead of hammering the same links.
    """
    now = time.time() if now is None else now
    cleaned_previous = {}
    if isinstance(previous, dict):
        for key, value in previous.items():
            entry = _clean_entry(value)
            if entry is not None:
                cleaned_previous[str(key)] = entry
    previous = cleaned_previous
    unique = {}
    for deal in deals or []:
        if not isinstance(deal, dict):
            continue
        link = str(deal.get("link") or "").strip()
        if not link.startswith(("http://", "https://")):
            continue
        key = link_key(link)
        if key and key not in unique:
            unique[key] = link
    ordered = sorted(
        unique.items(),
        key=lambda item: _finite((previous.get(item[0]) or {}).get("checked_at")) or 0.0,
    )[: max(1, int(limit))]

    results = {}
    if ordered:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
            futures = {
                pool.submit(_check_one, link, timeout): key
                for key, link in ordered
            }
            for future in concurrent.futures.as_completed(futures):
                results[futures[future]] = future.result()

    entries = dict(previous)
    for key, link in ordered:
        status, http_status = results.get(key, ("error", None))
        old = _clean_entry(entries.get(key)) or {}
        entry = {
            "link": link,
            "status": status,
            "http_status": http_status,
            "checked_at": now,
            "last_ok": old.get("last_ok"),
            "first_dead": old.get("first_dead"),
            "errors": max(0, int(old.get("errors") or 0)),
        }
        if status == "alive":
            entry["last_ok"] = now
            entry["first_dead"] = None
            entry["errors"] = 0
        elif status == "dead":
            entry["first_dead"] = old.get("first_dead") or now
        elif status == "error":
            entry["errors"] += 1
            if entry["errors"] >= MAX_CONSECUTIVE_ERRORS:
                entry["status"] = "dead"
                entry["first_dead"] = old.get("first_dead") or now
        else:
            # Blocked/unknown means the host answered but would not confirm the
            # deal; that breaks the consecutive-error chain.
            entry["errors"] = 0
        entries[key] = entry

    # Keep the status file from growing without bound as deals age out.
    cutoff = now - 60 * 86400
    entries = {
        key: value for key, value in entries.items()
        if (_finite((value or {}).get("checked_at")) or 0.0) >= cutoff
    }
    counts = {"alive": 0, "dead": 0, "blocked": 0, "unknown": 0, "error": 0}
    for entry in entries.values():
        status = (entry or {}).get("status")
        if status in counts:
            counts[status] += 1
    summary = {
        "checked": len(ordered),
        "deals": len(unique),
        "counts": counts,
        "checked_at": now,
        "dead": [
            {"link": entry.get("link"), "first_dead": entry.get("first_dead")}
            for entry in entries.values()
            if (entry or {}).get("status") == "dead"
        ][:50],
    }
    return entries, summary
