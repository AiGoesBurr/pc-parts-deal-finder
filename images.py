"""Product photos that are only used when the source page is about the same part.

A Bing image result is kept only when it links to a retailer or maker page whose
title contains every distinctive word and model number from the part name, and the
edition words (Ti, SUPER, XT, Pro, ...) match exactly. Anything else gets a
category placeholder instead.
"""
import html
import json
import logging
import math
import os
import re
import threading
import time
from urllib.parse import quote, urljoin, urlparse

import requests

import url_guard

logger = logging.getLogger("pcparts.images")

CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "images_v2.json")
VERIFIED_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "datasets", "verified_images.json")
THUMB_SIZES = (240, 480)
HIT_TTL = 30 * 86400
MISS_TTL = 3 * 86400
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
MAX_HTML_BYTES = 1024 * 1024
_OG_IMAGE_RE = re.compile(r'<meta property="og:image" content="(https://[^"]+)"')
TRUSTED_HOSTS = (
    "amazon.com", "amazon.co.uk", "amazon.ca", "amazon.de", "amazon.fr",
    "amazon.it", "amazon.es", "amazon.com.au", "amazon.co.jp", "amazon.com.mx",
    "amazon.nl", "amazon.se", "amazon.pl", "amazon.com.br", "amazon.sg",
    "amazon.ae", "amazon.in",
    "newegg.com", "newegg.ca", "bhphotovideo.com", "adorama.com",
    "microcenter.com", "walmart.com", "bestbuy.com", "bestbuy.ca",
    "pcpartpicker.com",
    "amd.com", "intel.com", "nvidia.com",
    "asus.com", "msi.com", "gigabyte.com", "asrock.com", "corsair.com",
    "crucial.com", "kingston.com", "samsung.com", "westerndigital.com",
    "seagate.com", "noctua.at", "bequiet.com", "lian-li.com", "nzxt.com",
    "thermaltake.com", "coolermaster.com", "arctic.de", "evga.com",
    "zotac.com", "pny.com", "sapphiretech.com", "xfxforce.com",
    "powercolor.com", "logitech.com", "razer.com", "steelseries.com",
    "hyperx.com", "dell.com", "lenovo.com", "hp.com", "acer.com", "lg.com",
    "benq.com", "aoc.com", "viewsonic.com", "fractal-design.com",
    "seasonic.com", "thermalright.com", "deepcool.com", "phanteks.com",
    "gskill.com", "teamgroupinc.com",
)

# Edition words that change which product it is; a title must agree with the name on these.
VARIANTS = {"ti", "super", "xt", "xtx", "gre", "pro", "max", "plus", "ultra", "evo", "xl", "lite", "elite", "se", "x3d"}
# Words that describe a category rather than identify a part.
GENERIC = {
    "amd", "intel", "nvidia", "geforce", "radeon", "core", "cores", "thread", "threads",
    "processor", "processors", "desktop", "gaming", "graphics", "card", "cards", "memory",
    "kit", "edition", "series", "rgb", "black", "white", "with", "and", "for", "the",
    "internal", "solid", "state", "drive", "drives", "hard", "storage", "ssd", "hdd", "nvme",
    "pcie", "gen", "ddr", "usb", "sata", "wifi", "wireless", "motherboard", "board", "cooler",
    "cpu", "gpu", "power", "supply", "modular", "fully", "fan", "fans", "case", "tower", "atx",
    "matx", "itx", "eatx", "mid", "full", "bundle", "retail", "oem", "tray", "box", "new",
    "bulk", "version", "model", "pack", "dual", "channel", "socket", "cache", "boost", "clock",
    "unlocked", "computer", "pc", "tempered", "glass", "airflow", "heatsink", "ram", "dimm",
    "gb", "tb", "mb", "mhz", "ghz", "gbps", "rpm", "nm", "mm", "cm", "inch", "watt", "watts",
    "mt", "ms", "system", "bluetooth", "rev", "color", "colour",
}
_SPEC_LEAD = {"gen", "pcie", "ddr", "usb", "wifi", "sata", "cl", "x", "rev"}
_UNIT_NEXT = {"core", "cores", "thread", "threads", "ghz", "pack", "channel", "fan", "fans", "port", "ports", "slot", "slots", "layer", "layers"}

_WORD = re.compile(r"[a-z0-9]+")
_UNIT = re.compile(r"(\d+)(?:gbps|gb|tb|mb|mhz|ghz|rpm|nm|mm|g|t|m|w)")
_KIT = re.compile(r"\d+x\d+(?:gb|tb|g)?")
_SPEC = re.compile(r"(?:gen|pcie|ddr|usb|wifi|sata|cl|hdmi|dp|x)\d+|m2|2230|2242|2260|2280|22110")
_SUFFIX = re.compile(r"\d+([a-z][a-z0-9]*)")

_bing_slots = threading.BoundedSemaphore(2)
_lock = threading.Lock()
_store = None
_verified = None
_verified_mtime = 0


def _signature(text):
    """Return (model numbers, distinctive words, edition words) for a part name or page title."""
    text = re.sub(r"\d+\.\d+", " ", (text or "").lower())
    text = re.sub(r"(?<![0-9])80\s*(?:\+|plus)", " 80plus ", text)
    raw = _WORD.findall(text)
    toks = []
    for i, tok in enumerate(raw):
        unit = _UNIT.fullmatch(tok)
        if unit:
            tok = unit.group(1)
        if tok.isdigit():
            prev = raw[i - 1] if i else ""
            nxt = raw[i + 1] if i + 1 < len(raw) else ""
            if prev in _SPEC_LEAD or nxt == "x" or nxt in _UNIT_NEXT:
                continue
        if _KIT.fullmatch(tok) or _SPEC.fullmatch(tok):
            continue
        toks.append(tok)
    model, used = set(), set()
    for i in range(len(toks) - 1):
        if toks[i][-1:].isdigit() and toks[i + 1] in VARIANTS:
            model.add(toks[i] + toks[i + 1])
            used.update((i, i + 1))
    model.update(t for i, t in enumerate(toks) if i not in used and any(c.isdigit() for c in t))
    variants = set()
    for t in toks:
        suffix = _SUFFIX.fullmatch(t)
        if t in VARIANTS:
            variants.add(t)
        elif suffix and suffix.group(1) in VARIANTS:
            variants.add(suffix.group(1))
    words = {t for t in toks if t.isalpha() and len(t) >= 3 and t not in GENERIC and t not in VARIANTS}
    return model, words, variants


def same_part(name, title):
    model, words, variants = _signature(name)
    if not model and not words:
        return False
    t_model, t_words, t_variants = _signature(title)
    return model <= t_model and words <= t_words and variants == t_variants


def _trusted(url):
    try:
        host = (urlparse(str(url or "")).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return any(host == domain or host.endswith("." + domain)
               for domain in TRUSTED_HOSTS)


def pick_photo(name, results):
    """Return the image of the first retailer or maker page that is about this part."""
    for r in results:
        if (str(r.get("murl") or "").startswith("https://") and _trusted(r.get("purl"))
                and same_part(name, r.get("t") or "")):
            return r["murl"]
    return None


def _close_response(response):
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _decode_text(chunks, response):
    raw = b"".join(chunks)
    encoding = getattr(response, "encoding", None) or "utf-8"
    try:
        return raw.decode(encoding, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _limited_text(response, limit=MAX_HTML_BYTES, stop_predicate=None):
    """Read a response body with a hard byte cap and optional early stop."""
    headers = getattr(response, "headers", None)
    if headers is not None:
        try:
            length = int(headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length > limit:
            raise requests.RequestException("response body too large")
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
            if total > limit:
                raise requests.RequestException("response body too large")
            chunks.append(chunk)
            if stop_predicate is not None:
                text = _decode_text(chunks, response)
                if stop_predicate(text):
                    return text
        return _decode_text(chunks, response)
    text = getattr(response, "text", None)
    if text is None:
        content = getattr(response, "content", b"")
        if isinstance(content, bytes):
            text = content.decode("utf-8", errors="replace")
        else:
            text = str(content or "")
    if len(text.encode("utf-8", errors="ignore")) > limit:
        raise requests.RequestException("response body too large")
    return text


def _head_stop(text):
    return bool(_OG_IMAGE_RE.search(text)) or "</head>" in text.lower()


def _bing_results(query):
    url = "https://www.bing.com/images/search?q=" + quote(query) + "&form=HDRSC2"
    response = requests.get(url, headers=HEADERS, timeout=12, stream=True)
    try:
        response.raise_for_status()
        text = _limited_text(response)
    finally:
        _close_response(response)
    results = []
    for m in re.finditer(r'm="(\{.*?\})"', text):
        try:
            results.append(json.loads(html.unescape(m.group(1))))
        except ValueError:
            continue
    return results


def _deal_photo(link):
    url = url_guard.normalize_http_url(link, ("slickdeals.net",))
    if not url:
        return None
    html_text = None
    for _ in range(5):
        response = None
        try:
            response = requests.get(
                url, headers=HEADERS, timeout=12, allow_redirects=False,
                stream=True,
            )
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                if not location:
                    return None
                url = url_guard.normalize_http_url(
                    urljoin(url, location), ("slickdeals.net",)
                )
                if not url:
                    return None
                continue
            response.raise_for_status()
            html_text = _limited_text(response, stop_predicate=_head_stop)
            break
        except requests.RequestException as e:
            logger.info("deal page fetch failed: %s", e)
            return None
        finally:
            if response is not None:
                _close_response(response)
    else:
        return None
    if html_text is None:
        return None
    m = _OG_IMAGE_RE.search(html_text)
    return html.unescape(m.group(1)) if m else None


def _lookup(name, link):
    """Return (url, settled). settled=False means the lookup failed and should be retried later."""
    if link:
        url = _deal_photo(link)
        if url:
            return url, True
    if not _bing_slots.acquire(timeout=1):
        return None, False
    try:
        results = _bing_results(name)
    except requests.RequestException as e:
        logger.info("image search failed for %s: %s", name, e)
        return None, False
    finally:
        _bing_slots.release()
    return pick_photo(name, results), True


def _valid_store_entry(entry):
    if not isinstance(entry, dict):
        return None
    try:
        timestamp = float(entry.get("at", 0))
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(timestamp):
        return None
    url = entry.get("url")
    if not isinstance(url, str):
        return None
    return {"url": url, "at": timestamp}


def _clean_store(payload):
    if not isinstance(payload, dict):
        return {}
    cleaned = {}
    for key, entry in payload.items():
        if not isinstance(key, str):
            continue
        valid = _valid_store_entry(entry)
        if valid is not None:
            cleaned[key] = valid
    return cleaned


def _load_store():
    global _store
    if _store is None:
        try:
            with open(CACHE_PATH, encoding="utf-8") as f:
                payload = json.load(f)
            _store = _clean_store(payload)
        except (OSError, ValueError):
            _store = {}
    return _store


def _save_store():
    os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
    tmp = CACHE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_store, f)
    os.replace(tmp, CACHE_PATH)


def _verified_key(name):
    return " ".join(str(name or "").lower().split())


def _valid_verified_url(url):
    """Verified photos are either remote HTTPS URLs or local reviewed images."""
    value = str(url or "")
    return value.startswith("https://") or value.startswith("/static/img/parts/")


def _load_verified():
    """Load manually verified images imported from a CSV export or reviewed locally."""
    global _verified, _verified_mtime
    try:
        mtime = os.path.getmtime(VERIFIED_PATH)
    except OSError:
        return {}
    if _verified is not None and mtime == _verified_mtime:
        return _verified
    try:
        with open(VERIFIED_PATH, encoding="utf-8") as handle:
            payload = json.load(handle)
        images = payload.get("images", {}) if isinstance(payload, dict) else {}
        if not isinstance(images, dict):
            logger.warning("verified_images.json has an invalid images object")
            images = {}
        _verified = {
            _verified_key(key): entry
            for key, entry in images.items()
            if isinstance(entry, dict) and _valid_verified_url(entry.get("url"))
        }
        _verified_mtime = mtime
    except (OSError, ValueError):
        _verified = {}
        _verified_mtime = mtime
    return _verified


def verified_image_entry(name):
    """Return the manually verified image record for a part name, if any."""
    return _load_verified().get(_verified_key(name))


def verified_image_url(name):
    entry = verified_image_entry(name)
    return entry.get("url") if entry else None


def _thumb_url(url, size):
    if not str(url).startswith("/static/img/parts/"):
        return None
    stem = os.path.splitext(os.path.basename(url))[0]
    return f"/static/img/parts/thumbs/{size}/{stem}.webp"


def verified_image_info(name):
    """Return a display image and responsive srcset when local thumbs exist."""
    entry = verified_image_entry(name)
    if not entry:
        return None
    url = str(entry.get("url") or "")
    if not url:
        return None
    if not url.startswith("/static/img/parts/"):
        return {"src": url, "srcset": None}
    root = os.path.dirname(os.path.abspath(__file__))
    srcset = []
    for size in THUMB_SIZES:
        thumb = _thumb_url(url, size)
        if thumb and os.path.exists(os.path.join(root, thumb.lstrip("/"))):
            srcset.append(f"{thumb} {size}w")
    if not srcset:
        return {"src": url, "srcset": None}
    return {"src": srcset[-1].split(" ")[0], "srcset": ", ".join(srcset)}


MAX_STORE_ENTRIES = 5000

def find_photo(name, link=None):
    """Return an image URL verified to show this part, or None."""
    manual = verified_image_url(name)
    if manual:
        return manual
    key = " ".join(name.lower().split()) + "|" + (link or "")
    with _lock:
        entry = _valid_store_entry(_load_store().get(key))
    if isinstance(entry, dict):
        ttl = HIT_TTL if entry.get("url") else MISS_TTL
        if time.time() - entry["at"] < ttl:
            return entry.get("url") or None
    url, settled = _lookup(name, link)
    if settled:
        with _lock:
            store = _load_store()
            store[key] = {"url": url or "", "at": time.time()}
            if len(store) > MAX_STORE_ENTRIES:
                def safe_at(item):
                    entry = item[1] if isinstance(item[1], dict) else {}
                    try:
                        return float(entry.get("at") or 0)
                    except (TypeError, ValueError, OverflowError):
                        return 0.0
                oldest = sorted(
                    store.items(), key=safe_at,
                )[: len(store) - MAX_STORE_ENTRIES]
                for stale_key, _ in oldest:
                    store.pop(stale_key, None)
            try:
                _save_store()
            except OSError as e:
                logger.warning("could not save image cache: %s", e)
    return url
