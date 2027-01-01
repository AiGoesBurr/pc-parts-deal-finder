"""Retailer API and affiliate-feed ingestion.

Scraping a search page is a fallback, not a price source. When credentials are
available this module pulls normalized products from retailer APIs or affiliate
feeds and lets the existing deal filters decide what belongs on the site.

Supported without extra services:
  * RETAILER_FEED_URLS: one or more JSON/CSV affiliate feeds. Each entry is
    "Source name|https://example.com/feed.json" (or just a URL).
  * BESTBUY_API_KEY: the Best Buy Products API.

The generic feed accepts a top-level list, {"items": [...]}, {"products": [...]}
or {"data": [...]}. Field names are deliberately forgiving so a retailer feed
does not need a custom adapter for every provider.
"""

import csv
import io
import json
import logging
import os
import time
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

import requests

import http_limits

logger = logging.getLogger(__name__)
TIMEOUT = (3.05, 10)
MAX_FEED_ROWS = 120
HEADERS = {
    "User-Agent": "pcparts-deal-finder/1.0 (+https://pc-parts-an-deals.foo/sources)",
    "Accept": "application/json,text/csv,text/plain,*/*",
}
BESTBUY_QUERIES = (
    "cpu", "graphics card", "ssd", "motherboard", "power supply", "memory",
    "monitor", "keyboard", "mouse", "headset", "computer case", "router",
    "ups", "webcam", "speakers",
)


def _number(value):
    if value is None:
        return None
    text = str(value).replace("$", "").replace(",", "").strip()
    if not text:
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    return number if 0 < number < 1_000_000 else None


def _text(value, limit=500):
    return " ".join(str(value or "").split())[:limit]


def _first(row, names):
    for name in names:
        if name in row and row[name] not in (None, ""):
            return row[name]
    return None


def _normalize(row, source):
    if not isinstance(row, dict):
        return None
    title = _text(_first(row, (
        "title", "name", "product_name", "productName", "shortDescription",
    )), 300)
    link = _text(_first(row, (
        "link", "url", "product_url", "productUrl", "clickUrl", "click_url",
    )), 2000)
    if not title or not link.startswith(("http://", "https://")):
        return None
    price = _number(_first(row, (
        "price", "sale_price", "salePrice", "current_price", "currentPrice",
    )))
    was_price = _number(_first(row, (
        "was_price", "wasPrice", "list_price", "listPrice", "regularPrice",
        "regular_price", "msrp",
    )))
    image = _text(_first(row, (
        "image", "image_url", "imageUrl", "thumbnail", "thumbnailUrl",
        "image_url_large",
    )), 2000)
    desc = _text(_first(row, (
        "desc", "description", "shortDescription", "summary",
    )), 600)
    pub = _text(_first(row, (
        "pubDate", "published_at", "publishedAt", "date", "updatedAt",
    )), 80)
    cat = _text(_first(row, ("cat", "category", "categoryName")), 80)
    merchant = _text(_first(row, ("merchant", "retailer", "seller", "brand")), 120)
    return {
        "title": title,
        "link": link,
        "desc": desc,
        "pub": pub,
        "price": price,
        "was_price": was_price,
        "image": image,
        "cat": cat,
        "merchant": merchant or source,
        "source": source,
    }


def _feed_entries():
    raw = os.environ.get("RETAILER_FEED_URLS") or ""
    entries = []
    for chunk in raw.replace("\r", "\n").replace(",", "\n").split("\n"):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "|" in chunk:
            name, url = chunk.split("|", 1)
            name = name.strip()[:80] or "Affiliate feed"
            url = url.strip()
        else:
            name = urlsplit(chunk).hostname or "Affiliate feed"
            url = chunk
        if url.startswith(("http://", "https://")):
            entries.append((name, url))
    return entries[:8]


def _rows_from_payload(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("items", "products", "data", "results", "deals"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
        # A single product object is still valid.
        if any(key in payload for key in ("title", "name", "product_name")):
            return [payload]
    return []


def _safe_url(url):
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return "invalid-url"
    host = parts.hostname or ""
    try:
        if parts.port:
            host += f":{parts.port}"
    except ValueError:
        return "invalid-url"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def _fetch_feed(name, url):
    started = time.time()
    response = None
    try:
        response = requests.get(url, headers=HEADERS, timeout=TIMEOUT, stream=True)
        response.raise_for_status()
        content_type = (response.headers.get("Content-Type") or "").lower()
        raw = http_limits.read_bytes(response, max_bytes=http_limits.DEFAULT_MAX_BYTES)
        if not raw and callable(getattr(response, "json", None)):
            payload = response.json()
            rows = _rows_from_payload(payload)
        else:
            text = raw.decode("utf-8-sig", errors="replace")
            if "json" in content_type or text.lstrip().startswith(("[", "{")):
                payload = json.loads(text)
                rows = _rows_from_payload(payload)
            else:
                rows = list(csv.DictReader(io.StringIO(text)))
        items = [
            item for item in (
                _normalize(row, name) for row in rows[:MAX_FEED_ROWS]
            ) if item
        ]
        return items, None, round(time.time() - started, 2)
    except Exception as exc:
        logger.warning(
            "retailer feed %s failed: %s for %s",
            name, type(exc).__name__, _safe_url(url),
        )
        return [], "feed request failed", round(time.time() - started, 2)
    finally:
        if response is not None:
            http_limits.close_response(response)


def _fetch_bestbuy():
    key = (os.environ.get("BESTBUY_API_KEY") or "").strip()
    if not key:
        return [], None, 0.0, False
    started = time.time()
    items = []
    errors = 0
    for query in BESTBUY_QUERIES:
        params = {
            "format": "json",
            "apiKey": key,
            "show": "sku,name,salePrice,regularPrice,url,image,shortDescription,categoryPath",
            "pageSize": 20,
            "onSale": "true",
            "active": "true",
        }
        url = "https://api.bestbuy.com/v1/products((search=%s))?%s" % (
            quote(query, safe=""), urlencode(params),
        )
        try:
            response = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
            response.raise_for_status()
            payload = response.json()
            for product in _rows_from_payload(payload):
                item = _normalize(product, "Best Buy")
                if item:
                    if not item["link"].startswith("http"):
                        item["link"] = "https://www.bestbuy.com" + item["link"]
                    items.append(item)
        except Exception as exc:
            errors += 1
            logger.warning(
                "Best Buy API query %s failed: %s",
                query, type(exc).__name__,
            )
    error = None
    if errors:
        error = f"{errors}/{len(BESTBUY_QUERIES)} queries failed"
    return items[:MAX_FEED_ROWS], error, round(time.time() - started, 2), True


def fetch_all():
    """Return (candidates, source_state).

    source_state values match the app's source-health record shape minus the
    attempt timestamp, which the caller adds.
    """
    candidates = []
    sources = {}
    for name, url in _feed_entries():
        items, error, duration = _fetch_feed(name, url)
        candidates.extend(items)
        sources[name] = {"count": len(items), "error": error, "duration": duration}
    bestbuy, error, duration, configured = _fetch_bestbuy()
    if configured:
        candidates.extend(bestbuy)
        sources["Best Buy API"] = {
            "count": len(bestbuy), "error": error, "duration": duration,
        }
    return candidates, sources
