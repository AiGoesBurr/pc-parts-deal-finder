"""Best-effort price verification for direct retailer deal links.

The deal feeds give us a title and a price, but links can outlive the listed
price. This module fetches a bounded sample of direct retailer pages, extracts
the visible product price and records whether the listed price still looks
close. It never hides a deal just because a retailer blocks the check.
"""

import concurrent.futures
import json
import logging
import math
import os
import re
import threading
import time
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

import pinned_http
import url_guard
from store_sync import optimistic_update

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
STORE_FILE = os.path.join(DATA_DIR, "deal_price_checks.json")
STORE_KEY = "pcparts:deal_price_checks"
ALLOWED_HOSTS = (
    "amazon.com", "newegg.com", "microcenter.com", "bhphotovideo.com",
    "bestbuy.com", "walmart.com", "woot.com", "target.com", "adorama.com",
    "ebay.com", "costco.com", "samsung.com", "dell.com", "lenovo.com",
    "hp.com", "monoprice.com", "corsair.com", "logitech.com", "razer.com",
    "neweggbusiness.com",
)
DIRECT_SOURCES = {"Newegg", "Micro Center"}
MAX_RECORDS = 2000
TTL = 30 * 86400
CHANGE_THRESHOLD = 5.0
MAX_REDIRECTS = 4
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
TIMEOUT = (3.05, 12)
CACHE_SECONDS = 30
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
_LOCK = threading.RLock()
_MUTATION_LOCK = threading.Lock()
_CACHE = {"at": 0.0, "checks": {}}
logger = logging.getLogger(__name__)


def _checked_at(value):
    if not isinstance(value, dict):
        return 0.0
    try:
        timestamp = float(value.get("checked_at") or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return timestamp if math.isfinite(timestamp) else 0.0


def _clean_check(value):
    if not isinstance(value, dict):
        return None
    raw_timestamp = value.get("checked_at")
    if raw_timestamp in (None, ""):
        timestamp = 0.0
    else:
        try:
            timestamp = float(raw_timestamp)
        except (TypeError, ValueError, OverflowError):
            return None
    if not math.isfinite(timestamp):
        return None
    cleaned = dict(value)
    cleaned["checked_at"] = timestamp
    for field in ("price", "listed_price", "delta_pct"):
        if field in cleaned and cleaned[field] is not None:
            try:
                number = float(cleaned[field])
            except (TypeError, ValueError, OverflowError):
                cleaned[field] = None
            else:
                cleaned[field] = number if math.isfinite(number) else None
    if not isinstance(cleaned.get("status"), str) or not cleaned.get("status"):
        cleaned["status"] = "unknown"
    cleaned["changed"] = bool(cleaned.get("changed"))
    return cleaned


def _clean_checks(data):
    if not isinstance(data, dict):
        return None
    cleaned = {}
    for link, value in data.items():
        entry = _clean_check(value)
        if entry is not None:
            cleaned[str(link)] = entry
    return cleaned


def _load():
    """Return checks, or None when a configured store is unreadable."""
    if upstash_configured():
        try:
            data = upstash_get_json_strict(STORE_KEY)
        except Exception as exc:
            logger.warning("price checks remote read failed: %s", exc)
            return None
        if data is None:
            return {}
        if isinstance(data, dict):
            return _clean_checks(data)
        logger.warning("price checks store has unexpected shape: %s", type(data).__name__)
        return None
    try:
        with open(STORE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            return _clean_checks(data)
        logger.warning("price checks file has unexpected shape: %s", type(data).__name__)
        return None
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None


def _save(checks):
    """Persist checks. Return False when a configured write fails."""
    now = time.time()
    if not isinstance(checks, dict):
        return False
    cleaned = {}
    for link, value in checks.items():
        entry = _clean_check(value)
        if entry is None:
            continue
        if now - entry["checked_at"] < TTL:
            cleaned[str(link)] = entry
    checks = cleaned
    if len(checks) > MAX_RECORDS:
        ordered = sorted(
            checks.items(), key=lambda item: _checked_at(item[1]),
            reverse=True,
        )[:MAX_RECORDS]
        checks = dict(ordered)
    if upstash_configured():
        try:
            upstash_set_json(STORE_KEY, checks)
            return True
        except Exception as exc:
            logger.warning("price checks remote write failed: %s", exc)
            return False
    try:
        os.makedirs(os.path.dirname(STORE_FILE), exist_ok=True)
        temporary = STORE_FILE + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(checks, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, STORE_FILE)
        return True
    except OSError as exc:
        logger.warning("price checks file write failed: %s", exc)
        return False


# Indirection keeps tests independent of the real Upstash client.
def upstash_configured():
    from lib import redis as upstash
    return upstash.configured()


def upstash_get_json_strict(key):
    from lib import redis as upstash
    return upstash.get_json_strict(key)


def upstash_set_json(key, value):
    from lib import redis as upstash
    return upstash.set_json(key, value)


def load_checks():
    now = time.time()
    with _LOCK:
        if now - _CACHE["at"] < CACHE_SECONDS:
            return dict(_CACHE["checks"])
        if _CACHE.get("refreshing"):
            # Another thread is already fetching; use the previous snapshot
            # instead of blocking every concurrent request on the same GET.
            return dict(_CACHE["checks"])
        _CACHE["refreshing"] = True
        generation = _CACHE.get("generation", 0)
    checks = _load()
    with _LOCK:
        _CACHE["refreshing"] = False
        if _CACHE.get("generation", 0) != generation:
            # A concurrent check write (or another load) updated the cache while
            # this read was in flight; keep the newer cache instead of clobbering it.
            return dict(_CACHE["checks"])
        if now - _CACHE["at"] < CACHE_SECONDS:
            return dict(_CACHE["checks"])
        if checks is None:
            # Negative-cache the outage for the cache window.
            _CACHE["at"] = now
            _CACHE["generation"] = generation + 1
            return dict(_CACHE["checks"])
        _CACHE.update(
            at=now, checks=checks, generation=generation + 1,
        )
        return dict(checks)


def check_for(link):
    value = load_checks().get(str(link or "").strip())
    return value if isinstance(value, dict) else None


def _number(value):
    try:
        number = float(str(value).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None
    return number if 0 < number < 1_000_000 else None


def _json_ld_price(node, depth=0):
    if depth > 64:
        return None
    if isinstance(node, dict):
        kind = node.get("@type")
        if kind in ("Product", "Offer", "AggregateOffer"):
            for key in ("price", "lowPrice"):
                value = _number(node.get(key))
                if value:
                    return value
        for value in node.values():
            found = _json_ld_price(value, depth + 1)
            if found:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _json_ld_price(value, depth + 1)
            if found:
                return found
    return None


def extract_price(html):
    """Extract the first credible product price from a retailer page."""
    text = html or ""
    try:
        soup = BeautifulSoup(text, "html.parser")
    except Exception:
        soup = None
    if soup is not None:
        for script in soup.select('script[type="application/ld+json"]'):
            try:
                data = json.loads(script.string or "")
            except (TypeError, ValueError, RecursionError):
                continue
            value = _json_ld_price(data)
            if value:
                return value
        for selector in (
            'meta[property="product:price:amount"]',
            'meta[property="og:price:amount"]',
            'meta[itemprop="price"]',
        ):
            tag = soup.select_one(selector)
            value = _number(tag.get("content")) if tag else None
            if value:
                return value
    match = re.search(
        r'"price"\s*:\s*"?(\d+(?:\.\d{1,2})?)', text, re.I
    )
    return _number(match.group(1)) if match else None


def _open_pinned(url):
    return pinned_http.open_pinned(
        url, headers=HEADERS, timeout=TIMEOUT,
        max_bytes=MAX_RESPONSE_BYTES,
    )


def _response_text(response):
    """Read a response with a hard byte limit before parsing it."""
    if hasattr(response, "read_text"):
        return response.read_text(MAX_RESPONSE_BYTES)
    if hasattr(response, "iter_content"):
        chunks = []
        total = 0
        for chunk in response.iter_content(64 * 1024):
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            total += len(chunk)
            if total > MAX_RESPONSE_BYTES:
                raise pinned_http.PinnedFetchError(
                    f"response body exceeds {MAX_RESPONSE_BYTES} bytes"
                )
            chunks.append(chunk)
        raw = b"".join(chunks)
        charset = None
        headers = getattr(response, "headers", None)
        try:
            charset = headers.get_content_charset() if headers else None
        except Exception:
            charset = None
        return raw.decode(charset or "utf-8", errors="replace")
    text = response.text
    if len(str(text).encode("utf-8", errors="ignore")) > MAX_RESPONSE_BYTES:
        raise pinned_http.PinnedFetchError(
            f"response body exceeds {MAX_RESPONSE_BYTES} bytes"
        )
    return text


def fetch_price(url):
    """Return (status, price) for a direct retailer URL."""
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        normalized = url_guard.normalize_http_url(current, ALLOWED_HOSTS)
        if not normalized:
            return "blocked", None
        try:
            response = _open_pinned(normalized)
        except pinned_http.UnsafeTarget:
            return "blocked", None
        except pinned_http.PinnedFetchError:
            return "error", None
        try:
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                if not location:
                    return "blocked", None
                current = urljoin(normalized, location)
                continue
            if response.status_code in (401, 403, 405, 429):
                return "blocked", None
            if response.status_code != 200:
                return "unavailable", None
            try:
                text = _response_text(response)
            except pinned_http.PinnedFetchError:
                return "error", None
            return "ok", extract_price(text)
        finally:
            close = getattr(response, "close", None)
            if close:
                close()
    return "blocked", None


def _is_direct(deal):
    if deal.get("source") in DIRECT_SOURCES:
        return True
    try:
        host = (urlsplit(deal.get("link") or "").hostname or "").lower()
    except ValueError:
        return False
    return any(host == item or host.endswith("." + item) for item in ALLOWED_HOSTS)


def check_deals(deals, limit=20, workers=4, now=None):
    now = time.time() if now is None else now
    checks = _load()
    if checks is None:
        logger.warning("price checks store is unreadable; skipping write")
        return {
            "checked": 0, "changed": 0, "statuses": {},
            "error": "price check store is unavailable",
        }
    candidates = [
        deal for deal in (deals or [])
        if isinstance(deal, dict) and deal.get("link") and _is_direct(deal)
    ]
    candidates.sort(key=lambda deal: _checked_at(checks.get(deal["link"])))
    selected = candidates[:max(1, min(100, int(limit)))]

    def run(deal):
        try:
            status, price = fetch_price(deal["link"])
        except Exception as exc:
            logger.warning("price check failed for %s: %s", deal.get("link"), exc)
            status, price = "error", None
        listed = _number(deal.get("price"))
        delta = None
        if price is not None and listed:
            delta = round((price - listed) / listed * 100, 2)
        return deal["link"], {
            "checked_at": now,
            "status": status,
            "price": price,
            "listed_price": listed,
            "delta_pct": delta,
            # A higher verified price means the advertised price is stale. A
            # lower live price is still a valid (better) deal, not a reason to
            # hide it.
            "changed": bool(delta is not None and delta >= CHANGE_THRESHOLD),
        }

    results = {}
    if selected:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, int(workers))
        ) as pool:
            for link, check in pool.map(run, selected):
                results[link] = check
    def mutate(current):
        current.update(results)
        return {"checks": current}, current

    outcome = optimistic_update(
        _load, _save, mutate, _MUTATION_LOCK,
        unavailable=None, write_failed=None,
        remote_lock_key=STORE_KEY,
    )
    if outcome is None:
        return {
            "checked": len(results),
            "changed": sum(1 for check in results.values() if check.get("changed")),
            "statuses": {},
            "error": "price check store write failed",
        }
    checks = outcome["checks"]
    with _LOCK:
        _CACHE.update(
            at=0.0, checks=dict(checks),
            generation=_CACHE.get("generation", 0) + 1,
        )
    statuses = {}
    for check in results.values():
        statuses[check["status"]] = statuses.get(check["status"], 0) + 1
    return {
        "checked": len(results),
        "changed": sum(1 for check in results.values() if check.get("changed")),
        "statuses": statuses,
    }
