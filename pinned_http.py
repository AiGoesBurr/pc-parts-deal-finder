"""Pinned public-IP HTTP fetches shared by deal image and price checks.

A hostname is resolved once, every resolved address must be globally routable,
and the connection is then made to the validated IP while TLS/SNI and the Host
header keep the original hostname. This removes the DNS-rebinding window
between validation and fetch.
"""
from __future__ import annotations

import ipaddress
import socket
import ssl
from urllib.parse import urlsplit

import certifi
import urllib3

_TLS_CONTEXT = ssl.create_default_context(cafile=certifi.where())
_TLS_CONTEXT.minimum_version = ssl.TLSVersion.TLSv1_2


class UnsafeTarget(Exception):
    """Raised when a URL host does not resolve exclusively to public IPs."""


class PinnedFetchError(Exception):
    """Raised when every validated IP failed to serve the request."""


class PinnedResponse:
    """Small requests-like wrapper around an open urllib3 response."""

    def __init__(self, response, pool, max_bytes=None):
        self.status_code = int(response.status)
        self.headers = response.headers
        self._response = response
        self._pool = pool
        self.max_bytes = max_bytes

    def _limit(self, max_bytes=None):
        limit = self.max_bytes if max_bytes is None else max_bytes
        try:
            limit = int(limit) if limit is not None else None
        except (TypeError, ValueError):
            limit = None
        return limit if limit and limit > 0 else None

    def _check_length(self, limit):
        if limit is None:
            return
        try:
            length = int(self.headers.get("Content-Length"))
        except (TypeError, ValueError):
            return
        if length > limit:
            raise PinnedFetchError(
                f"response body exceeds {limit} bytes"
            )

    def iter_content(self, chunk_size=64 * 1024, max_bytes=None):
        limit = self._limit(max_bytes)
        self._check_length(limit)
        total = 0
        try:
            while True:
                chunk = self._response.read(int(chunk_size), decode_content=True)
                if not chunk:
                    break
                total += len(chunk)
                if limit is not None and total > limit:
                    raise PinnedFetchError(
                        f"response body exceeds {limit} bytes"
                    )
                yield chunk
        except (urllib3.exceptions.HTTPError, OSError) as exc:
            raise PinnedFetchError(str(exc)) from exc

    def read_text(self, max_bytes=None):
        limit = self._limit(max_bytes)
        self._check_length(limit)
        chunks = []
        total = 0
        try:
            while True:
                size = 64 * 1024
                if limit is not None:
                    size = min(size, limit - total + 1)
                chunk = self._response.read(size, decode_content=True)
                if not chunk:
                    break
                total += len(chunk)
                if limit is not None and total > limit:
                    raise PinnedFetchError(
                        f"response body exceeds {limit} bytes"
                    )
                chunks.append(chunk)
        except (urllib3.exceptions.HTTPError, OSError) as exc:
            raise PinnedFetchError(str(exc)) from exc
        raw = b"".join(chunks)
        charset = None
        try:
            charset = self.headers.get_content_charset()
        except Exception:
            charset = None
        return raw.decode(charset or "utf-8", errors="replace")

    @property
    def text(self):
        return self.read_text()

    def close(self):
        try:
            self._response.release_conn()
        except Exception:
            pass
        try:
            self._response.close()
        except Exception:
            pass
        try:
            self._pool.close()
        except Exception:
            pass


def resolve_public_ips(host, port=443):
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise UnsafeTarget() from exc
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
                raise UnsafeTarget()
        except ValueError as exc:
            raise UnsafeTarget() from exc
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise UnsafeTarget()
    return addresses


def _timeout(timeout):
    if isinstance(timeout, (tuple, list)) and len(timeout) == 2:
        return urllib3.Timeout(connect=float(timeout[0]), read=float(timeout[1]))
    return urllib3.Timeout(connect=float(timeout), read=float(timeout))


def open_pinned(url, headers=None, timeout=8.0, method="GET", max_bytes=None):
    """Open a GET stream to the validated public IP for ``url``."""
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise UnsafeTarget() from exc
    host = parts.hostname or ""
    scheme = parts.scheme
    if scheme not in ("http", "https") or not host:
        raise UnsafeTarget()
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise UnsafeTarget() from exc
    addresses = resolve_public_ips(host, port)
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    host_header = f"[{host}]" if ":" in host else host
    if port not in (80, 443):
        host_header += f":{port}"
    request_headers = dict(headers or {})
    request_headers["Host"] = host_header
    timeout_value = _timeout(timeout)
    last_error = None
    for address in sorted(addresses, key=lambda value: ":" in value):
        pool = None
        try:
            if scheme == "https":
                pool = urllib3.HTTPSConnectionPool(
                    address,
                    port=port,
                    timeout=timeout_value,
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
                    timeout=timeout_value,
                    maxsize=1,
                    block=True,
                    retries=False,
                )
            response = pool.urlopen(
                method,
                target,
                headers=request_headers,
                redirect=False,
                retries=False,
                preload_content=False,
                decode_content=True,
                timeout=timeout_value,
            )
            return PinnedResponse(response, pool, max_bytes=max_bytes)
        except (urllib3.exceptions.HTTPError, ssl.SSLError, OSError) as exc:
            last_error = exc
            if pool is not None:
                pool.close()
    if last_error is not None:
        raise PinnedFetchError(str(last_error)) from last_error
    raise UnsafeTarget()
