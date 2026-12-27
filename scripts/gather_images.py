"""Gather candidate product photos for review.

This is the image counterpart to the parts CSV workflow. It searches retailer
listings and exact product pages, keeps the title/page each image came from,
and downloads a local thumbnail. Nothing is marked "verified" automatically:
the review gallery shows the actual pictures side by side so a person (or an
agent) can pick the one that matches the part.

Typical use
-----------
    python scripts/gather_images.py --limit 6
    python scripts/gather_images.py --names image_targets.csv --per-part 6
    python scripts/gather_images.py --cat gpu --cat cpu --limit 8 --force

Outputs
-------
    data/image_candidates/<category>/<slug>/c01.jpg
    data/image_candidates/<category>/<slug>/meta.json
    data/image_candidates/manifest.json
    data/image_candidates/review.html
    data/image_candidates/sheets/<category>-01.jpg

Open ``review.html``, pick one photo per part, and download the CSV. Then run
``python scripts/import_images.py <downloaded csv>``. The gallery keeps a
source page and confidence label for every candidate so a wrong match is easy
to spot.
"""
import argparse
import csv
import html
import io
import json
import os
import re
import sys
import time
import webbrowser
from datetime import datetime, timezone
from urllib.parse import quote, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageOps

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import cache  # noqa: E402
import images as image_utils  # noqa: E402
import og_image  # noqa: E402
import url_guard  # noqa: E402
from ranking import (  # noqa: E402
    board_form_ok,
    cpu_model_key,
    gpu_model_key,
    is_consumer_memory,
    is_current_psu,
    is_current_storage,
    is_eligible,
)

try:
    import cloudscraper
except ImportError:  # pragma: no cover - cloudscraper is in requirements
    cloudscraper = None

CANDIDATE_ROOT = os.path.join(ROOT, "data", "image_candidates")
MANIFEST_PATH = os.path.join(CANDIDATE_ROOT, "manifest.json")
REVIEW_PATH = os.path.join(CANDIDATE_ROOT, "review.html")
SHEET_DIR = os.path.join(CANDIDATE_ROOT, "sheets")
SITE_BASE = os.environ.get("SITE_BASE_URL", "https://pc-parts-an-deals.foo").rstrip("/")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}
MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_IMAGE_PIXELS = 50_000_000
THUMB_SIZE = (460, 460)
DEFAULT_PER_PART = 6
DEFAULT_DELAY = 0.9

CATEGORY_ORDER = [
    "cpu", "gpu", "motherboard", "memory", "storage", "psu", "case", "cooler",
    "monitor", "keyboard", "mouse", "headphones", "webcam", "router", "network",
    "ups", "sound", "speakers", "external_storage", "thermal_paste",
    "surge_protector",
]
CAT_LABELS = {
    "cpu": "CPU",
    "gpu": "Graphics card",
    "motherboard": "Motherboard",
    "memory": "Memory",
    "storage": "Storage",
    "psu": "Power supply",
    "case": "Case",
    "cooler": "CPU cooler",
    "monitor": "Monitor",
    "keyboard": "Keyboard",
    "mouse": "Mouse",
    "headphones": "Headphones",
    "webcam": "Webcam",
    "router": "Router",
    "network": "Network adapter",
    "ups": "UPS",
    "sound": "Sound card",
    "speakers": "Speakers",
    "external_storage": "External storage",
    "thermal_paste": "Thermal paste",
    "surge_protector": "Surge protector",
}
CACHE_KEYS = {
    "cpu": "cpus",
    "gpu": "gpus",
    "motherboard": "motherboard",
    "memory": "memory",
    "storage": "storage",
    "psu": "psu",
    "case": "case",
    "cooler": "cooler",
    "monitor": "monitor",
    "keyboard": "keyboard",
    "mouse": "mouse",
    "headphones": "headphones",
    "webcam": "webcam",
    "router": "router",
    "network": "network",
    "ups": "ups",
    "sound": "sound",
    "speakers": "speakers",
    "external_storage": "external_storage",
    "thermal_paste": "thermal_paste",
    "surge_protector": "surge_protector",
}
CAT_QUERY_TERMS = {
    "cpu": "processor",
    "gpu": "graphics card",
    "motherboard": "motherboard",
    "memory": "RAM",
    "storage": "SSD",
    "psu": "power supply",
    "case": "PC case",
    "cooler": "CPU cooler",
    "monitor": "monitor",
    "keyboard": "keyboard",
    "mouse": "mouse",
    "headphones": "headphones",
    "webcam": "webcam",
    "router": "router",
    "network": "network adapter",
    "ups": "UPS",
    "sound": "sound card",
    "speakers": "speakers",
    "external_storage": "external drive",
    "thermal_paste": "thermal paste",
    "surge_protector": "surge protector",
}
CAT_KEYWORDS = [
    ("thermal_paste", ("thermal paste", "thermal compound")),
    ("external_storage", ("external drive", "external ssd", "external hdd", "nas")),
    ("motherboard", ("motherboard", "b650", "b760", "x670", "z790", "z890", "b850", "x870")),
    ("cooler", ("cooler", "aio", "heatsink", "fan")),
    ("psu", ("power supply", "psu", "80+ gold", "80+ platinum")),
    ("case", ("case", "chassis", "tower")),
    ("storage", ("ssd", "nvme", "hard drive", "hdd")),
    ("memory", ("ddr4", "ddr5", "ram", "memory")),
    ("gpu", ("geforce", "radeon", "rtx", "gtx", "arc ", "graphics card", "gpu")),
    ("cpu", ("ryzen", "core i", "core ultra", "processor", "cpu")),
    ("monitor", ("monitor",)),
    ("keyboard", ("keyboard",)),
    ("mouse", ("mouse", "mice")),
    ("headphones", ("headphone", "headset", "earbud")),
    ("webcam", ("webcam",)),
    ("router", ("router", "mesh")),
    ("network", ("network adapter", "wifi adapter", "wi-fi adapter")),
    ("ups", ("ups", "battery backup", "uninterruptible")),
    ("sound", ("sound card",)),
    ("speakers", ("speaker",)),
    ("surge_protector", ("surge protector", "power strip")),
]

# Brand shortlists for categories where the old mirror is full of generic,
# long-discontinued cases and coolers. The full category table is unchanged;
# this only decides which products get image work first.
CASE_BRANDS = re.compile(
    r"Lian Li|Corsair|Fractal|NZXT|Phanteks|be quiet|Montech|Thermaltake|"
    r"Cooler Master|Deepcool|Antec|ASUS|MSI|Hyte|SSUPD|SilverStone",
    re.I,
)
COOLER_BRANDS = re.compile(
    r"Noctua|Thermalright|Deepcool|ARCTIC|Arctic|be quiet|Cooler Master|NZXT|"
    r"Corsair|Lian Li|Scythe|ID-COOLING|Montech|Phanteks|Thermaltake|"
    r"Alphacool|EKWB",
    re.I,
)
NOISE_URL_RE = re.compile(
    r"(?:logo|sprite|favicon|pixel|tracking|placeholder|avatar|payment|"
    r"transparent|spacer|badge|promo|banner|social|icon[-_/])",
    re.I,
)
NOISE_TITLE_RE = re.compile(
    r"\b(?:logo|wallpaper|sticker|decal|t-shirt|mug|poster|review|benchmark|"
    r"teardown|unboxing|comparison|driver|firmware|manual|empty box|box only|"
    r"for parts|parts only|screen protector|case for)\b",
    re.I,
)
SYSTEM_NOISE_RE = re.compile(
    r"\b(?:gaming pc|desktop pc|desktop computer|pre-?built|laptop|notebook|"
    r"workstation|all-in-one|complete system|computer system|gaming rig)\b",
    re.I,
)
SYSTEM_SPEC_RE = re.compile(r"\b(?:intel core|ryzen|windows \d+|pre-?built)\b", re.I)
CATEGORY_NOISE_RE = {
    "gpu": re.compile(r"\b(?:water block|backplate|support bracket|gpu bracket|riser|"
                      r"vertical mount|cable|adapter|dock)\b", re.I),
    "cpu": re.compile(r"\b(?:motherboard combo|cpu combo|combo|bundle|tray only|"
                      r"without cooler|server|workstation)\b", re.I),
    "memory": re.compile(r"\b(?:so-?dimm|notebook|laptop|ecc|registered|server)\b", re.I),
    "storage": re.compile(r"\b(?:enclosure|docking station|dock|adapter|cable|"
                          r"external)\b", re.I),
    "psu": re.compile(r"\b(?:cable kit|adapter|test bench|mining)\b", re.I),
    "case": re.compile(r"\b(?:case fan|fan kit|replacement fan|open frame|test bench)\b", re.I),
    "cooler": re.compile(r"\b(?:mounting kit|bracket|replacement fan|thermal paste|"
                         r"water block)\b", re.I),
    "motherboard": re.compile(r"\b(?:cpu combo|bundle|motherboard only|for parts)\b", re.I),
    "monitor": re.compile(r"\b(?:monitor stand|monitor arm|mount|bracket)\b", re.I),
    "keyboard": re.compile(r"\b(?:keycaps|wrist rest|switch puller)\b", re.I),
    "mouse": re.compile(r"\b(?:mouse pad|mousepad|skates|grip tape)\b", re.I),
    "headphones": re.compile(r"\b(?:ear pads|replacement cable|headphone stand)\b", re.I),
}
IMAGE_HOST_RE = re.compile(r"^[a-z0-9.-]+$", re.I)
AMAZON_IMAGE_ID_RE = re.compile(r"/images/I/([A-Za-z0-9+_-]+)")


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _norm_name(name):
    return " ".join(str(name or "").lower().split())


def slugify(text):
    slug = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return (slug[:90].rstrip("-") or "part")


def _capacity_label(gb):
    try:
        value = float(gb)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    if value >= 1000 and abs(value / 1000 - round(value / 1000)) < 0.001:
        return f"{int(round(value / 1000))}TB"
    return f"{value:g}GB"


def _clean_base(name):
    text = html.unescape(str(name or ""))
    text = re.sub(r"[®™©]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    for sep in (",", " (", " w/", " with ", " featuring "):
        if sep in text:
            head = text.split(sep, 1)[0].strip()
            if len(head) >= 8:
                text = head
    text = re.sub(r"\s+", " ", text).strip(" -–—|")
    return text[:110].strip()


def _contains_term(text, term):
    return bool(re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", text or "", re.I))


def _append_once(text, value):
    value = str(value or "").strip()
    if value and not _contains_term(text, value):
        text = f"{text} {value}".strip()
    return text


def query_for(part):
    """Build a short retailer search query from a catalog row."""
    name = part.get("name") or ""
    cat = part.get("cat") or part.get("category") or ""
    brand = str(part.get("brand") or "").strip()
    model = str(part.get("model") or "").strip()
    if model and len(model) <= 60 and not re.fullmatch(r"[\d.]+", model):
        base = model if brand and brand.lower() in model.lower() else f"{brand} {model}".strip()
    else:
        base = _clean_base(name)
    base = re.sub(r"\s+", " ", base).strip()
    if cat == "storage":
        base = _append_once(base, _capacity_label(part.get("capacity_gb")))
    elif cat == "memory":
        base = _append_once(base, _capacity_label(part.get("capacity_gb")))
        base = _append_once(base, part.get("module_type"))
        speed = part.get("speed_ghz")
        if speed:
            try:
                mhz = int(round(float(speed) * 1000))
                if mhz >= 1000:
                    base = _append_once(base, f"{mhz}MHz")
            except (TypeError, ValueError):
                pass
    elif cat == "psu" and part.get("wattage"):
        base = _append_once(base, f"{int(part['wattage'])}W")
    term = CAT_QUERY_TERMS.get(cat)
    if term:
        base = _append_once(base, term)
    return re.sub(r"\s+", " ", base).strip()[:140]


def short_query_for(part):
    brand = str(part.get("brand") or "").strip()
    model = str(part.get("model") or "").strip()
    if model and len(model) <= 50 and not re.fullmatch(r"[\d.]+", model):
        base = model if brand and brand.lower() in model.lower() else f"{brand} {model}".strip()
    else:
        base = _clean_base(part.get("name") or "")
    return base[:110].strip()


def infer_category(name):
    low = (name or "").lower()
    for cat, words in CAT_KEYWORDS:
        if any(word in low for word in words):
            return cat
    return None


def _host(url):
    try:
        return (urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def _public_url(url, image=False):
    """Only fetch public HTTP(S) URLs; resolve DNS and reject private hosts."""
    normalized = url_guard.public_http_url(url)
    if not normalized:
        return None
    try:
        parts = urlsplit(normalized)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if not host or not IMAGE_HOST_RE.match(host):
        return None
    if parts.scheme == "http":
        parts = parts._replace(scheme="https")
    if image and not parts.path:
        return None
    return parts.geturl()


def _source_label(url):
    host = _host(url)
    labels = {
        "newegg.com": "Newegg",
        "amazon.com": "Amazon",
        "pcpartpicker.com": "PCPartPicker",
        "bhphotovideo.com": "B&H",
        "bestbuy.com": "Best Buy",
        "microcenter.com": "Micro Center",
        "walmart.com": "Walmart",
        "adorama.com": "Adorama",
        "ebay.com": "eBay",
        "corsair.com": "Corsair",
        "samsung.com": "Samsung",
        "asus.com": "ASUS",
        "msi.com": "MSI",
        "gigabyte.com": "Gigabyte",
        "asrock.com": "ASRock",
        "lian-li.com": "Lian Li",
        "nzxt.com": "NZXT",
        "fractal-design.com": "Fractal Design",
    }
    for domain, label in labels.items():
        if host == domain or host.endswith("." + domain):
            return label
    return host.removeprefix("www.") or "Web"


def _canonical_image_key(url):
    url = str(url or "").strip()
    if not url:
        return ""
    host = _host(url)
    if "amazon.com" in host:
        match = AMAZON_IMAGE_ID_RE.search(url)
        if match:
            return "amazon:" + match.group(1)
    parts = urlsplit(url)
    return f"{parts.hostname or ''}{(parts.path or '').rstrip('/').lower()}"


def _full_size_image_url(url):
    """Ask Amazon/Newegg for a larger version of a thumbnail, when possible."""
    url = str(url or "").strip()
    if "amazon.com" in _host(url):
        return re.sub(r"\._[A-Za-z0-9_,]+_\.(jpg|jpeg|png|webp)$", r".\1", url, flags=re.I)
    if "neweggimages.com" in _host(url):
        url = re.sub(r"/(?:ProductImageCompressAll\d+|productimage/nb\d+|ProductImage)/",
                     "/ProductImageCompressAll1280/", url, flags=re.I)
    return url


def _title_noise(title):
    return bool(NOISE_TITLE_RE.search(title or ""))


def _url_noise(url):
    return bool(NOISE_URL_RE.search(url or "")) or str(url).lower().endswith(".svg")


# ---------------------------------------------------------------------------
# catalog / target loading
# ---------------------------------------------------------------------------

def _part_record(row, cat):
    name = str(row.get("name") or "").strip()
    if not name:
        return None
    link = ""
    for key in ("link", "price_link", "source_url"):
        value = str(row.get(key) or "").strip()
        if not value.startswith(("http://", "https://")):
            continue
        host = _host(value)
        if any(bad in host for bad in ("passmark", "videocardbenchmark", "cpubenchmark")):
            continue
        if host == "pcpartpicker.com" and urlsplit(value).path in ("", "/"):
            continue
        link = value
        if key != "source_url":
            break
    part = {
        "name": name,
        "cat": cat,
        "brand": row.get("brand"),
        "model": row.get("model"),
        "price": row.get("price"),
        "link": link,
        "capacity_gb": row.get("capacity_gb"),
        "module_type": row.get("module_type"),
        "speed_ghz": row.get("speed_ghz"),
        "wattage": row.get("wattage"),
    }
    part["slug"] = slugify(name)
    part["query"] = query_for(part)
    return part


def _dedupe_models(cat, rows):
    if cat not in ("cpu", "gpu"):
        return rows
    metric = "mark" if cat == "cpu" else "score"
    best = {}
    for row in rows:
        key = cpu_model_key(row.get("name") or "") if cat == "cpu" else gpu_model_key(
            row.get("name") or "")
        if not key:
            continue
        if key not in best or (row.get(metric) or 0) > (best[key].get(metric) or 0):
            best[key] = row
    return list(best.values())


def load_catalog_parts(region="us", categories=None, limit=6, include_all=False):
    """Choose a sensible first batch of parts from the local snapshot."""
    data = cache.load_cache(region) or {}
    if not data:
        raise SystemExit("No local parts snapshot. Run python scripts/refresh_data.py first.")
    categories = categories or ["cpu", "gpu", "storage", "psu", "memory"]
    parts, seen = [], set()
    for cat in categories:
        key = CACHE_KEYS.get(cat)
        if not key:
            continue
        rows = [r for r in (data.get(key) or []) if is_eligible(cat, r)]
        if not include_all:
            if cat == "storage":
                rows = [r for r in rows if is_current_storage(r)]
            elif cat == "psu":
                rows = [r for r in rows if is_current_psu(r)]
            elif cat == "memory":
                rows = [r for r in rows if is_consumer_memory(r)]
            elif cat == "case":
                rows = [r for r in rows if 40 <= (r.get("price") or 0) <= 300
                        and CASE_BRANDS.search(r.get("name") or "")]
            elif cat == "cooler":
                rows = [r for r in rows if 18 <= (r.get("price") or 0) <= 250
                        and COOLER_BRANDS.search(r.get("name") or "")]
            elif cat == "motherboard":
                rows = [r for r in rows if 75 <= (r.get("price") or 0)
                        and board_form_ok(r)]
        rows = _dedupe_models(cat, rows)
        if cat == "memory":
            rows = [r for r in rows if r.get("price_per_gb")]
            rows.sort(key=lambda r: (r.get("price_per_gb") or 999, -(r.get("price") or 0)))
        else:
            rows.sort(key=lambda r: (r.get("value") or 0, r.get("price") or 0), reverse=True)
        picked = 0
        for row in rows:
            part = _part_record(row, cat)
            if not part:
                continue
            dedupe = (part["cat"], _norm_name(part["name"]))
            if dedupe in seen:
                continue
            seen.add(dedupe)
            parts.append(part)
            picked += 1
            if limit and picked >= limit:
                break
    return parts


def _number(value):
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _read_name_rows(path):
    rows = []
    if path.lower().endswith((".csv", ".tsv")):
        with open(path, newline="", encoding="utf-8-sig") as handle:
            sample = handle.read(2048)
            handle.seek(0)
            try:
                dialect = csv.Sniffer().sniff(sample, delimiters=",\t;")
            except csv.Error:
                dialect = csv.excel
            for row in csv.DictReader(handle, dialect=dialect):
                lowered = {re.sub(r"[^a-z0-9]+", "_", str(k).lower()).strip("_"): v
                           for k, v in row.items()}
                def first(*keys):
                    return next((lowered.get(k) for k in keys if lowered.get(k)), None)
                name = first("name", "part", "product", "part_name")
                if not name:
                    continue
                rows.append({
                    "name": str(name).strip(),
                    "category": str(first("category", "cat", "type") or "").strip().lower(),
                    "link": str(first("link", "url", "product_url", "page_url") or "").strip(),
                    "brand": first("brand", "manufacturer"),
                    "model": first("model", "model_number"),
                    "capacity_gb": first("capacity_gb", "capacity"),
                    "module_type": first("module_type", "memory_type", "ram_type"),
                    "speed_ghz": first("speed_ghz", "speed"),
                    "wattage": first("wattage", "watts", "watt"),
                })
    else:
        with open(path, encoding="utf-8-sig") as handle:
            for line in handle:
                name = line.strip()
                if name and not name.startswith("#"):
                    rows.append({"name": name})
    return rows


def load_names_file(path, default_cat=None, limit=0):
    parts, seen = [], set()
    for row in _read_name_rows(path):
        name = row["name"]
        cat = row.get("category") if row.get("category") in CAT_LABELS else (
            default_cat or infer_category(name))
        if not cat:
            print(f"skip (no category): {name}")
            continue
        speed = _number(row.get("speed_ghz"))
        if speed is not None and speed > 100:
            speed = round(speed / 1000, 3)
        wattage = _number(row.get("wattage"))
        part = {
            "name": name,
            "cat": cat,
            "brand": row.get("brand"),
            "model": row.get("model"),
            "price": None,
            "link": row.get("link") or "",
            "capacity_gb": _capacity_gb(row.get("capacity_gb")) if row.get("capacity_gb") else None,
            "module_type": row.get("module_type"),
            "speed_ghz": speed,
            "wattage": int(wattage) if wattage else None,
        }
        part["slug"] = slugify(name)
        part["query"] = query_for(part)
        key = (cat, _norm_name(name))
        if key in seen:
            continue
        seen.add(key)
        parts.append(part)
        if limit and len(parts) >= limit:
            break
    return parts


# ---------------------------------------------------------------------------
# retailer parsers
# ---------------------------------------------------------------------------

def _json_after(text, marker):
    match = re.search(re.escape(marker) + r"\s*=\s*", text or "")
    if not match:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(text[match.end():])
        return data
    except (ValueError, TypeError):
        return None


def parse_newegg_search(text):
    """Parse Newegg's server-rendered __initialState__ search payload."""
    data = _json_after(text or "", "window.__initialState__")
    if not isinstance(data, dict):
        return []
    results = []
    for product in data.get("Products") or []:
        if not isinstance(product, dict) or product.get("IsCombo"):
            continue
        cell = product.get("ItemCell") or {}
        desc = cell.get("Description") or {}
        title = str(desc.get("Title") or desc.get("LineDescription") or "").strip()
        image_name = str((cell.get("NewImage") or {}).get("ImageName") or "").strip()
        if not title or not image_name:
            continue
        feature = cell.get("Feature") or {}
        if feature.get("IsRefurbished") or re.search(
                r"\b(?:refurbished|renewed|used|open box|for parts)\b", title, re.I):
            continue
        item = str(cell.get("Item") or product.get("ProductNumber") or "").strip()
        if not item:
            continue
        image_url = ("https://c1.neweggimages.com/ProductImageCompressAll1280/"
                     + quote(image_name, safe=""))
        results.append({
            "title": title,
            "image_url": image_url,
            "page_url": f"https://www.newegg.com/p/{item}",
            "source": "Newegg",
            "price": cell.get("FinalPrice"),
            "rank": len(results),
        })
    return results


def parse_amazon_search(text):
    """Parse an Amazon search results page without relying on tracking links."""
    soup = BeautifulSoup(text or "", "html.parser")
    results = []
    for block in soup.select('[data-component-type="s-search-result"]'):
        img = block.select_one("img.s-image")
        asin = str(block.get("data-asin") or "").strip()
        if not img or not asin:
            continue
        title = str(img.get("alt") or "").strip()
        image_url = str(img.get("src") or "").strip()
        if not title or not image_url:
            continue
        price_el = block.select_one(".a-price .a-offscreen")
        price = None
        if price_el:
            match = re.search(r"[\d,.]+", price_el.get_text(" ", strip=True))
            if match:
                try:
                    price = float(match.group(0).replace(",", ""))
                except ValueError:
                    price = None
        sponsored = bool(block.select_one(".puis-sponsored-label-text")) or "/sspa/click" in str(
            (block.select_one("a.a-link-normal") or {}).get("href", "")
        )
        results.append({
            "title": title,
            "image_url": _full_size_image_url(image_url),
            "page_url": f"https://www.amazon.com/dp/{asin}",
            "source": "Amazon",
            "price": price,
            "sponsored": sponsored,
            "rank": len(results),
        })
    return results


def _jsonld_images(value, out, depth=0):
    if depth > 8 or value is None:
        return
    if isinstance(value, list):
        for item in value:
            _jsonld_images(item, out, depth + 1)
        return
    if not isinstance(value, dict):
        return
    image = value.get("image")
    if isinstance(image, str):
        out.append(image)
    elif isinstance(image, list):
        out.extend(v for v in image if isinstance(v, str))
    elif isinstance(image, dict):
        for key in ("url", "contentUrl", "@id"):
            if isinstance(image.get(key), str):
                out.append(image[key])
    for item in value.values():
        if isinstance(item, (dict, list)):
            _jsonld_images(item, out, depth + 1)


def extract_page_images(text, base_url):
    """Return likely product photos from an exact product page."""
    soup = BeautifulSoup(text or "", "html.parser")
    urls = []
    for selector, attr in (
        ('meta[property="og:image"]', "content"),
        ('meta[property="og:image:secure_url"]', "content"),
        ('meta[name="twitter:image"]', "content"),
        ('link[rel="image_src"]', "href"),
    ):
        for tag in soup.select(selector):
            value = tag.get(attr)
            if value:
                urls.append(value)
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            payload = json.loads(script.string or script.get_text() or "null")
        except (ValueError, TypeError):
            continue
        _jsonld_images(payload, urls)
    for tag in soup.select('img#landingImage, img[itemprop="image"], img[data-old-hires]'):
        value = tag.get("data-old-hires") or tag.get("src") or tag.get("data-src")
        if value:
            urls.append(value)
    clean = []
    seen = set()
    for raw in urls:
        raw = html.unescape(str(raw or "").strip())
        if raw.startswith("//"):
            raw = "https:" + raw
        full = _public_url(urljoin(base_url, raw), image=True)
        if not full or _url_noise(full):
            continue
        key = _canonical_image_key(full)
        if not key or key in seen:
            continue
        seen.add(key)
        clean.append(full)
        if len(clean) >= 4:
            break
    return clean


MARKETING_WORDS = {
    "series", "compatible", "certified", "plus", "gold", "platinum", "bronze",
    "silver", "titanium", "modular", "non", "fully", "atx", "pcie", "power",
    "supply", "supplies", "internal", "external", "solid", "state", "drive",
    "ssd", "hdd", "nvme", "desktop", "laptop", "gaming", "computer", "pc",
    "memory", "ram", "kit", "model", "new", "white", "black", "rgb", "argb",
    "tempered", "glass", "steel", "included", "warranty", "year", "years",
    "version", "gen", "ready", "native", "cable", "cables", "color", "colour",
}
MODEL_JOIN_WORDS = {
    "pro", "max", "plus", "ultra", "evo", "xt", "xtx", "x3d", "ti", "super",
    "shift", "gold", "silver", "bronze", "platinum", "titanium",
}


def _tokens(text):
    return re.findall(r"[a-z0-9]+", str(text or "").lower())


def _model_codes(text):
    """Codes such as PRO850G, RM850X, 990PRO, B580, 4000D."""
    toks = _tokens(text)
    codes = set()
    for index, token in enumerate(toks):
        if len(token) >= 3 and re.search(r"[a-z]", token) and re.search(r"\d", token):
            codes.add(token)
        if index + 1 < len(toks):
            nxt = toks[index + 1]
            joined = token + nxt
            if (token in MODEL_JOIN_WORDS or nxt in MODEL_JOIN_WORDS) and re.search(r"\d", joined):
                codes.add(joined)
    return codes


def _capacity_gb(text):
    """Read total capacity, preferring the number before a (2 x N) kit note."""
    text = str(text or "")
    match = re.search(r"(\d+(?:\.\d+)?)\s*TB\b", text, re.I)
    if match:
        return round(float(match.group(1)) * 1000)
    match = re.search(r"(\d+)\s*GB\s*\(\s*\d+\s*x\s*\d+", text, re.I)
    if match:
        return int(match.group(1))
    match = re.search(r"(\d+)\s*GB\b", text, re.I)
    return int(match.group(1)) if match else None


def _ddr_generation(text):
    match = re.search(r"\bDDR([45])\b", str(text or ""), re.I)
    return match.group(1) if match else None


def _memory_speed(text):
    match = re.search(r"(\d{4,5})\s*(?:MHz|MT/s|MTs)\b", str(text or ""), re.I)
    return int(match.group(1)) if match else None


def _psu_watts(text):
    match = re.search(r"(\d{3,4})\s*W\b", str(text or ""), re.I)
    return int(match.group(1)) if match else None


def _filtered_words(name):
    _, words, _ = image_utils._signature(name)
    return {word for word in words if word not in MARKETING_WORDS}


def _model_subset(model, title_model):
    """Match model numbers, allowing retailer suffixes such as 216 -> 216RX."""
    for token in model:
        if token in title_model:
            continue
        # "216RX" is the retail name for a Lancool 216; "H5" must not match
        # an unrelated "510" just because the digit is a prefix.
        if (token.isdigit() and len(token) >= 3
                and any(other.startswith(token) and other[len(token):].isalpha()
                        for other in title_model)):
            continue
        return False
    return True


def _normalize_for_match(text):
    """Strip marketing phrases that are not part of the model identity."""
    text = str(text or "")
    text = re.sub(r"80\s*(?:\+|plus)\s*(?:gold|platinum|silver|bronze|titanium)?",
                  " ", text, flags=re.I)
    text = re.sub(r"\b(?:ATX|PCIe)\s*[\d.]+\b", " ", text, flags=re.I)
    text = re.sub(r"\b(?:fully|non)[- ]modular\b", " ", text, flags=re.I)
    text = re.sub(r"\b(?:compatible|certified|power\s+suppl(?:y|ies))\b", " ", text, flags=re.I)
    return text


def _match_signature(text):
    return image_utils._signature(_normalize_for_match(text))


def match_confidence(part_name, title, cat=None):
    """'high' for the same model, 'medium' for a safe variant match, else None."""
    if image_utils.same_part(part_name, title):
        return "high"
    try:
        model, words, variants = _match_signature(part_name)
        t_model, t_words, t_variants = _match_signature(title)
    except Exception:
        return None
    if not model or variants != t_variants:
        return None

    part_capacity = _capacity_gb(part_name)
    title_capacity = _capacity_gb(title)
    if part_capacity and title_capacity and part_capacity != title_capacity:
        return None
    if cat == "memory":
        part_ddr, title_ddr = _ddr_generation(part_name), _ddr_generation(title)
        if part_ddr and title_ddr and part_ddr != title_ddr:
            return None
        part_speed, title_speed = _memory_speed(part_name), _memory_speed(title)
        if part_speed and title_speed and part_speed != title_speed:
            return None
    if cat == "psu":
        part_watts, title_watts = _psu_watts(part_name), _psu_watts(title)
        if part_watts and title_watts and part_watts != title_watts:
            return None

    part_codes = _model_codes(_normalize_for_match(part_name))
    title_codes = _model_codes(_normalize_for_match(title))
    if part_codes:
        if not part_codes <= title_codes:
            return None
    elif not _model_subset(model, t_model):
        return None

    part_words = _filtered_words(_normalize_for_match(part_name))
    title_words = _filtered_words(_normalize_for_match(title))
    if part_words and not part_words <= title_words:
        return None
    return "medium"


# ---------------------------------------------------------------------------
# harvesting
# ---------------------------------------------------------------------------

CHALLENGE_RE = re.compile(
    r"just a moment|robot check|captcha|enable javascript and cookies|"
    r"http-equiv=[\"']refresh[\"']",
    re.I,
)


def _looks_like_challenge(text):
    text = text or ""
    return len(text) < 120_000 and bool(CHALLENGE_RE.search(text))


class Harvester:
    def __init__(self, sources, timeout=25, delay=DEFAULT_DELAY):
        self.sources = {s.strip().lower() for s in sources if s.strip()}
        self.timeout = timeout
        self.delay = max(0.0, delay)
        self._last = 0.0
        self.bing_misses = 0
        self.bing_off = False
        self.session = self._new_session()

    def _new_session(self):
        if cloudscraper is not None:
            session = cloudscraper.create_scraper(
                browser={"browser": "chrome", "platform": "windows", "mobile": False}
            )
        else:
            session = requests.Session()
        session.headers.update(HEADERS)
        return session

    def _wait(self):
        if not self.delay:
            return
        elapsed = time.time() - self._last
        if elapsed < self.delay:
            time.sleep(self.delay - elapsed)
        self._last = time.time()

    def get(self, url, referer=None):
        url = _public_url(url)
        if not url:
            return None
        headers = {"Referer": referer} if referer else None
        for attempt in range(2):
            self._wait()
            try:
                current = url
                response = None
                for _ in range(6):
                    response = self.session.get(
                        current, headers=headers, timeout=self.timeout,
                        allow_redirects=False,
                    )
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("Location")
                        close = getattr(response, "close", None)
                        if close:
                            close()
                        if not location:
                            return None
                        current = _public_url(urljoin(current, location))
                        if not current:
                            return None
                        continue
                    break
                else:
                    return None
                if response is None:
                    return None
                response.raise_for_status()
                if not _looks_like_challenge(response.text):
                    return response
                if attempt == 0:
                    # A fresh Cloudflare cookie jar usually clears this.
                    time.sleep(1.5)
                    self.session = self._new_session()
                    continue
                return None
            except Exception as exc:  # network/Cloudflare variance is expected
                if attempt == 0:
                    time.sleep(1.0)
                    self.session = self._new_session()
                    continue
                print(f"    ! fetch failed: {urlsplit(url).hostname}: {type(exc).__name__}")
                return None
        return None


def _candidate(part, title, image_url, page_url, source, confidence=None, price=None, **extra):
    image_url = _full_size_image_url(_public_url(image_url, image=True) or "")
    page_url = _public_url(page_url) or ""
    if not image_url or not page_url or _url_noise(image_url) or _title_noise(title):
        return None
    cat = part.get("cat") or ""
    if cat != "prebuilt":
        if SYSTEM_NOISE_RE.search(title or ""):
            return None
        if (re.search(r"\bgaming desktop\b", title or "", re.I)
                and SYSTEM_SPEC_RE.search(title or "")):
            return None
    noise = CATEGORY_NOISE_RE.get(cat)
    if noise and noise.search(title or ""):
        return None
    if confidence is None:
        confidence = match_confidence(part["name"], title, part.get("cat"))
    if not confidence:
        return None
    record = {
        "title": str(title or "").strip()[:240],
        "image_url": image_url,
        "page_url": page_url,
        "source": source or _source_label(page_url),
        "confidence": confidence,
        "price": price,
    }
    record.update({k: v for k, v in extra.items() if v is not None})
    return record


def _page_candidates(part, harvester):
    link = part.get("link") or ""
    if not link or "page" not in harvester.sources:
        return []
    response = harvester.get(link)
    if response is None:
        return []
    urls = extract_page_images(response.text, response.url or link)
    out = []
    for url in urls:
        record = _candidate(part, part["name"], url, response.url or link,
                            _source_label(link), confidence="high")
        if record:
            out.append(record)
    return out


def _search_candidates(part, harvester, query, source):
    if source == "newegg":
        response = harvester.get("https://www.newegg.com/p/pl?d=" + quote(query))
        rows = parse_newegg_search(response.text) if response is not None else []
    elif source == "amazon":
        response = harvester.get("https://www.amazon.com/s?k=" + quote(query))
        rows = parse_amazon_search(response.text) if response is not None else []
    else:
        return []
    out = []
    for row in rows[:24]:
        confidence = match_confidence(part["name"], row["title"], part.get("cat"))
        if not confidence:
            continue
        record = _candidate(
            part, row["title"], row["image_url"], row["page_url"], row["source"],
            confidence=confidence, price=row.get("price"), search_rank=row.get("rank"),
        )
        if record:
            out.append(record)
    return out


def _bing_candidates(part, harvester, limit=4):
    if "bing" not in harvester.sources or harvester.bing_off:
        return []
    try:
        results = image_utils._bing_results(part["query"])
    except Exception:
        results = []
    out = []
    for result in results[:30]:
        title = result.get("t") or ""
        if not image_utils.same_part(part["name"], title):
            continue
        page = result.get("purl") or ""
        if not image_utils._trusted(page):
            continue
        record = _candidate(part, title, result.get("murl"), page,
                            _source_label(page), confidence="high")
        if record:
            out.append(record)
        if len(out) >= limit:
            break
    if out:
        harvester.bing_misses = 0
    else:
        harvester.bing_misses += 1
        if harvester.bing_misses >= 2:
            harvester.bing_off = True
            print("  (Bing returned no relevant results twice; skipping it for the rest of this run)")
    return out


_SOURCE_PRIORITY = {"page": 0, "Newegg": 1, "Amazon": 2, "Bing": 3}


def rank_candidates(candidates, per_part):
    seen, kept = set(), []
    def sort_key(c):
        confidence = 0 if c.get("confidence") == "high" else 1
        priority = _SOURCE_PRIORITY.get(c.get("source"), 2)
        sponsored = 1 if c.get("sponsored") else 0
        rank = c.get("search_rank")
        return (confidence, sponsored, priority, rank if rank is not None else 999)
    for cand in sorted(candidates, key=sort_key):
        key = _canonical_image_key(cand.get("image_url"))
        if not key or key in seen:
            continue
        seen.add(key)
        kept.append(cand)
        if len(kept) >= per_part:
            break
    for index, cand in enumerate(kept, start=1):
        cand["id"] = f"c{index:02d}"
    return kept


def save_thumbnail(session, candidate, folder):
    """Download one image and save a small local review copy."""
    url = _public_url(candidate.get("image_url"), image=True)
    if not url:
        return None
    referer = candidate.get("page_url") or ""
    response = None
    try:
        for _ in range(6):
            response = session.get(
                url, headers={**HEADERS, "Referer": referer}, timeout=25,
                stream=True, allow_redirects=False,
            )
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                close = getattr(response, "close", None)
                if close:
                    close()
                if not location:
                    return None
                url = _public_url(urljoin(url, location), image=True)
                if not url:
                    return None
                response = None
                continue
            break
        else:
            return None
        if response is None:
            return None
        response.raise_for_status()
        ctype = (response.headers.get("Content-Type") or "").lower()
        if ctype and not ctype.startswith("image/"):
            return None
        length = response.headers.get("Content-Length")
        if length and int(length) > MAX_IMAGE_BYTES:
            return None
        buffer = io.BytesIO()
        size = 0
        for chunk in response.iter_content(64 * 1024):
            if not chunk:
                continue
            size += len(chunk)
            if size > MAX_IMAGE_BYTES:
                return None
            buffer.write(chunk)
        if size < 1500:
            return None
        buffer.seek(0)
        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        with Image.open(buffer) as source:
            source.load()
            width, height = source.size
            if width < 100 or height < 100:
                return None
            if max(width, height) / max(1, min(width, height)) > 8:
                return None
            image = ImageOps.exif_transpose(source)
            if image.mode in ("RGBA", "LA") or (
                    image.mode == "P" and "transparency" in image.info):
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.split()[-1])
                image = background
            else:
                image = image.convert("RGB")
            image.thumbnail(THUMB_SIZE, Image.LANCZOS)
            destination = os.path.join(folder, candidate["id"] + ".jpg")
            image.save(destination, "JPEG", quality=86, optimize=True)
            candidate["width"] = width
            candidate["height"] = height
            candidate["thumb_width"], candidate["thumb_height"] = image.size
            candidate["bytes"] = size
            return destination
    except Exception as exc:
        print(f"    ! image failed: {type(exc).__name__}")
        return None


def gather_part(part, harvester, per_part, force=False):
    folder = os.path.join(CANDIDATE_ROOT, part["cat"], part["slug"])
    meta_path = os.path.join(folder, "meta.json")
    if os.path.exists(meta_path) and not force:
        try:
            with open(meta_path, encoding="utf-8") as handle:
                meta = json.load(handle)
            if meta.get("candidates"):
                print(f"  cached ({len(meta['candidates'])} candidates)")
                return meta
        except (OSError, ValueError):
            pass

    candidates = []
    if "page" in harvester.sources and part.get("link"):
        candidates.extend(_page_candidates(part, harvester))
    if "newegg" in harvester.sources:
        candidates.extend(_search_candidates(part, harvester, part["query"], "newegg"))
    if "amazon" in harvester.sources:
        candidates.extend(_search_candidates(part, harvester, part["query"], "amazon"))
    if len(candidates) < per_part:
        short = short_query_for(part)
        if short and short.lower() != part["query"].lower():
            if "newegg" in harvester.sources:
                candidates.extend(_search_candidates(part, harvester, short, "newegg"))
            if "amazon" in harvester.sources and len(candidates) < per_part:
                candidates.extend(_search_candidates(part, harvester, short, "amazon"))
    if len(candidates) < per_part and "bing" in harvester.sources:
        candidates.extend(_bing_candidates(part, harvester, limit=per_part))

    ranked = rank_candidates(candidates, per_part)
    for cand in ranked:
        cand["source"] = cand.get("source") or _source_label(cand.get("page_url"))
    os.makedirs(folder, exist_ok=True)
    image_session = requests.Session()
    image_session.headers.update(HEADERS)
    accepted = []
    for cand in ranked:
        if save_thumbnail(image_session, cand, folder):
            accepted.append(cand)
    if not accepted:
        print("  no usable candidates")
        return None

    meta = {
        "part": {k: part.get(k) for k in
                 ("name", "cat", "slug", "brand", "model", "price", "link", "query")},
        "candidates": accepted,
        "updated": _now_iso(),
    }
    os.makedirs(folder, exist_ok=True)
    tmp = meta_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(meta, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, meta_path)
    print(f"  {len(accepted)} candidates -> {os.path.relpath(folder, ROOT)}")
    return meta


# ---------------------------------------------------------------------------
# manifest, review gallery, contact sheets
# ---------------------------------------------------------------------------

def collect_metas():
    metas = []
    if not os.path.isdir(CANDIDATE_ROOT):
        return metas
    for cat in os.listdir(CANDIDATE_ROOT):
        cat_dir = os.path.join(CANDIDATE_ROOT, cat)
        if not os.path.isdir(cat_dir) or cat == "sheets":
            continue
        for slug in os.listdir(cat_dir):
            path = os.path.join(cat_dir, slug, "meta.json")
            if not os.path.isfile(path):
                continue
            try:
                with open(path, encoding="utf-8") as handle:
                    meta = json.load(handle)
            except (OSError, ValueError):
                continue
            if isinstance(meta, dict) and meta.get("part"):
                metas.append(meta)
    metas.sort(key=lambda m: (
        CATEGORY_ORDER.index(m["part"]["cat"]) if m["part"].get("cat") in CATEGORY_ORDER else 99,
        _norm_name(m["part"].get("name")),
    ))
    return metas


def write_manifest(metas):
    os.makedirs(CANDIDATE_ROOT, exist_ok=True)
    payload = {
        "generated": _now_iso(),
        "site": SITE_BASE,
        "count": len(metas),
        "parts": metas,
    }
    tmp = MANIFEST_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, MANIFEST_PATH)
    return payload


def _relpath(path):
    return os.path.relpath(path, CANDIDATE_ROOT).replace("\\", "/")


def _review_payload(metas):
    payload = []
    for meta in metas:
        part = dict(meta["part"])
        candidates = []
        for cand in meta.get("candidates") or []:
            local = cand.get("local") or _relpath(os.path.join(
                CANDIDATE_ROOT, part["cat"], part["slug"], cand["id"] + ".jpg"))
            candidates.append({
                "id": cand["id"],
                "src": local,
                "image_url": cand["image_url"],
                "page_url": cand.get("page_url"),
                "title": cand.get("title"),
                "source": cand.get("source"),
                "confidence": cand.get("confidence"),
                "width": cand.get("width"),
                "height": cand.get("height"),
                "price": cand.get("price"),
            })
        part["candidates"] = candidates
        part["site_url"] = f"{SITE_BASE}/part/{part['cat']}/{part['slug']}"
        part["selected"] = ""
        payload.append(part)
    return payload


def _esc(value):
    return html.escape(str(value or ""), quote=True)


def write_review(metas):
    payload = _review_payload(metas)
    data_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    cards = []
    for part in payload:
        candidates = part["candidates"]
        candidate_html = []
        for cand in candidates:
            badge_class = "high" if cand["confidence"] == "high" else "medium"
            badge_text = "Likely match" if cand["confidence"] == "high" else "Check title"
            price = ""
            if cand.get("price"):
                try:
                    price = f"<span class=\"price\">${float(cand['price']):,.2f}</span>"
                except (TypeError, ValueError):
                    price = ""
            candidate_html.append(f"""
        <label class="candidate" data-id="{_esc(cand['id'])}">
          <input type="radio" name="pick-{_esc(part['slug'])}" value="{_esc(cand['id'])}">
          <span class="photo"><img src="{_esc(cand['src'])}" alt="{_esc(part['name'])} - candidate {_esc(cand['id'])}" loading="lazy"></span>
          <span class="meta">
            <span class="badge {badge_class}">{badge_text}</span>
            <span class="source">{_esc(cand['source'])}</span> {price}
            <span class="id">{_esc(cand['id'])}</span>
            <span class="title" title="{_esc(cand['title'])}">{_esc(cand['title'])}</span>
            <a class="open" href="{_esc(cand['page_url'])}" target="_blank" rel="noopener nofollow">Open source page &rarr;</a>
          </span>
        </label>""")
        if not candidate_html:
            candidate_html.append('<p class="empty">No candidates yet. Try the search links above, or rerun with --force.</p>')
        price = ""
        if part.get("price"):
            try:
                price = f"${float(part['price']):,.2f}"
            except (TypeError, ValueError):
                price = ""
        cards.append(f"""
      <section class="part" data-cat="{_esc(part['cat'])}" data-name="{_esc(_norm_name(part['name']))}" data-slug="{_esc(part['slug'])}">
        <header>
          <div>
            <span class="cat">{_esc(CAT_LABELS.get(part['cat'], part['cat']))}</span>
            <h2>{_esc(part['name'])}</h2>
            <p class="sub">{_esc(part.get('brand'))}{(' &middot; ' + _esc(price)) if price else ''} &middot; query: <code>{_esc(part.get('query'))}</code></p>
          </div>
          <div class="links">
            <a href="{_esc(part['site_url'])}" target="_blank" rel="noopener">Part page</a>
            <a href="https://www.newegg.com/p/pl?d={quote(part.get('query') or '')}" target="_blank" rel="noopener nofollow">Newegg search</a>
            <a href="https://www.amazon.com/s?k={quote(part.get('query') or '')}" target="_blank" rel="noopener nofollow">Amazon search</a>
            <span class="picked" data-picked="0">Not picked</span>
          </div>
        </header>
        <div class="grid">{''.join(candidate_html)}
        </div>
      </section>""")

    template = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Product image review</title>
<style>
:root {{ color-scheme: dark; --bg:#0b1220; --card:#111c2e; --line:#2a3a52; --text:#eef4ff; --muted:#9fb0c7; --blue:#60a5fa; --green:#34d399; --amber:#fbbf24; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--text); font:15px/1.45 system-ui,Segoe UI,sans-serif; }}
header.top {{ position:sticky; top:0; z-index:5; background:rgba(11,18,32,.96); border-bottom:1px solid var(--line); padding:14px 20px; backdrop-filter:blur(8px); }}
h1 {{ margin:0 0 4px; font-size:20px; }}
.top p {{ margin:0; color:var(--muted); font-size:13px; }}
.toolbar {{ display:flex; flex-wrap:wrap; gap:10px; align-items:center; margin-top:12px; }}
.toolbar input[type=search] {{ flex:1 1 260px; min-width:200px; padding:9px 11px; border-radius:7px; border:1px solid var(--line); background:#0f1a2b; color:var(--text); }}
.toolbar select {{ padding:9px 10px; border-radius:7px; border:1px solid var(--line); background:#0f1a2b; color:var(--text); }}
button, .button {{ border:0; border-radius:7px; padding:9px 13px; font-weight:650; cursor:pointer; background:#2563eb; color:#fff; text-decoration:none; display:inline-block; }}
button.secondary {{ background:#24344d; color:var(--text); }}
button:disabled {{ opacity:.45; cursor:not-allowed; }}
.progress {{ color:var(--muted); font-size:13px; margin-left:auto; }}
main {{ max-width:1500px; margin:0 auto; padding:18px 20px 80px; }}
.part {{ background:var(--card); border:1px solid var(--line); border-radius:12px; margin:0 0 18px; overflow:hidden; }}
.part > header {{ display:flex; gap:16px; justify-content:space-between; padding:14px 16px; border-bottom:1px solid var(--line); }}
.part h2 {{ margin:3px 0 2px; font-size:17px; overflow-wrap:anywhere; }}
.cat {{ display:inline-block; color:var(--blue); font-size:11px; font-weight:800; letter-spacing:.08em; text-transform:uppercase; }}
.sub {{ margin:0; color:var(--muted); font-size:12px; overflow-wrap:anywhere; }}
.sub code {{ color:#c7d6ee; }}
.links {{ text-align:right; font-size:12px; white-space:nowrap; }}
.links a {{ color:var(--blue); margin-left:12px; }}
.picked {{ display:block; margin-top:5px; color:var(--muted); }}
.picked.yes {{ color:var(--green); }}
.grid {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(230px,1fr)); gap:12px; padding:14px 16px 16px; }}
.candidate {{ position:relative; display:flex; flex-direction:column; background:#0d1727; border:2px solid transparent; border-radius:9px; overflow:hidden; cursor:pointer; }}
.candidate:hover {{ border-color:#3b82f6; }}
.candidate.selected {{ border-color:var(--green); box-shadow:0 0 0 1px var(--green); }}
.candidate input {{ position:absolute; opacity:0; pointer-events:none; }}
.photo {{ display:flex; align-items:center; justify-content:center; height:185px; background:#f8fafc; }}
.photo img {{ max-width:100%; max-height:100%; object-fit:contain; }}
.meta {{ display:block; padding:9px 10px 10px; font-size:12px; color:var(--muted); }}
.badge {{ display:inline-block; padding:2px 6px; border-radius:999px; font-size:10px; font-weight:800; text-transform:uppercase; letter-spacing:.04em; }}
.badge.high {{ background:#064e3b; color:#a7f3d0; }}
.badge.medium {{ background:#78350f; color:#fde68a; }}
.source {{ color:#dbeafe; font-weight:650; margin-left:5px; }}
.price {{ color:var(--green); margin-left:5px; }}
.id {{ float:right; font-family:ui-monospace,monospace; color:var(--blue); }}
.title {{ display:block; margin:6px 0; line-height:1.3; max-height:3.9em; overflow:hidden; }}
.open {{ color:var(--blue); }}
.empty {{ color:var(--muted); padding:8px 0; }}
.note {{ background:#10233b; border:1px solid #1e4f7a; border-radius:10px; padding:12px 14px; margin:0 0 18px; color:#cfe3ff; font-size:13px; }}
.note code {{ color:#fff; }}
.hidden {{ display:none !important; }}
@media (max-width:700px) {{
  .part > header {{ flex-direction:column; }}
  .links {{ text-align:left; }}
  .links a {{ margin:0 12px 0 0; }}
  .photo {{ height:220px; }}
}}
</style>
</head>
<body>
<header class="top">
  <h1>Product image review</h1>
  <p>Pick the photo that shows the exact part. Selections stay in this browser until you export the CSV.</p>
  <div class="toolbar">
    <input id="search" type="search" placeholder="Filter by part name or category...">
    <select id="cat"><option value="">All categories</option>{''.join(f'<option value="{_esc(c)}">{_esc(CAT_LABELS.get(c, c))}</option>' for c in CATEGORY_ORDER if any(p['cat'] == c for p in payload))}</select>
    <label><input id="unpicked" type="checkbox"> Only unpicked</label>
    <button id="export">Download verified_images.csv</button>
    <button id="copy" class="secondary">Copy CSV</button>
    <button id="reset" class="secondary">Reset picks</button>
    <span class="progress" id="progress"></span>
  </div>
</header>
<main>
  <p class="note">Export the CSV, save it in <code>data/image_candidates/</code>, then run
  <code>python scripts/import_images.py "data/image_candidates/verified_images.csv"</code>.
  The importer checks that each image URL still loads before writing <code>datasets/verified_images.json</code>.</p>
  {''.join(cards) if cards else '<p>No candidate folders yet. Run <code>python scripts/gather_images.py</code> first.</p>'}
</main>
<script>
const DATA = {data_json};
const KEY = "pcparts-image-picks-v1";
let picks = {{}};
try {{ picks = JSON.parse(localStorage.getItem(KEY) || "{{}}") || {{}}; }} catch (e) {{ picks = {{}}; }}

function save() {{
  try {{ localStorage.setItem(KEY, JSON.stringify(picks)); }} catch (e) {{}}
}}
function selectedFor(part) {{ return picks[part.name] || ""; }}
function refresh() {{
  let picked = 0, total = 0;
  document.querySelectorAll(".part").forEach(section => {{
    const part = DATA.find(p => p.slug === section.dataset.slug);
    if (!part) return;
    const choice = selectedFor(part);
    if (part.candidates.length) total++;
    if (choice) picked++;
    section.querySelectorAll(".candidate").forEach(card => {{
      const on = card.dataset.id === choice;
      card.classList.toggle("selected", on);
      const input = card.querySelector("input");
      if (input) input.checked = on;
    }});
    const label = section.querySelector("[data-picked]");
    label.textContent = choice ? ("Picked " + choice) : (part.candidates.length ? "Not picked" : "No candidates");
    label.classList.toggle("yes", !!choice);
  }});
  document.getElementById("progress").textContent = picked + " / " + total + " picked";
  document.getElementById("export").disabled = picked === 0;
  document.getElementById("copy").disabled = picked === 0;
  applyFilter();
}}
function applyFilter() {{
  const q = document.getElementById("search").value.trim().toLowerCase();
  const cat = document.getElementById("cat").value;
  const unpicked = document.getElementById("unpicked").checked;
  document.querySelectorAll(".part").forEach(section => {{
    const part = DATA.find(p => p.slug === section.dataset.slug) || {{}};
    const hit = (!q || section.dataset.name.includes(q) || (part.name || "").toLowerCase().includes(q)
                 || (part.cat || "").includes(q));
    const catOk = !cat || section.dataset.cat === cat;
    const pickOk = !unpicked || !selectedFor(part);
    section.classList.toggle("hidden", !(hit && catOk && pickOk));
  }});
}}
function csvCell(value) {{
  const s = String(value == null ? "" : value);
  return /[",\\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
}}
function csvText() {{
  const rows = ["name,image_url,source_page,source"];
  DATA.forEach(part => {{
    const id = selectedFor(part);
    if (!id) return;
    const cand = part.candidates.find(c => c.id === id);
    if (!cand) return;
    rows.push([part.name, cand.image_url, cand.page_url, cand.source].map(csvCell).join(","));
  }});
  return rows.join("\\n") + "\\n";
}}
function download() {{
  const blob = new Blob([csvText()], {{type: "text/csv;charset=utf-8"}});
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "verified_images.csv";
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
}}
document.querySelectorAll(".candidate").forEach(card => {{
  card.addEventListener("click", event => {{
    if (event.target.closest("a")) return;
    // The card is a <label> containing a radio. Without this, the label
    // forwards a second click to the radio and the pick toggles back off.
    event.preventDefault();
    const section = card.closest(".part");
    const part = DATA.find(p => p.slug === section.dataset.slug);
    if (!part) return;
    const id = card.dataset.id;
    picks[part.name] = (picks[part.name] === id) ? "" : id;
    if (!picks[part.name]) delete picks[part.name];
    save();
    refresh();
  }});
}});
document.getElementById("search").addEventListener("input", applyFilter);
document.getElementById("cat").addEventListener("change", applyFilter);
document.getElementById("unpicked").addEventListener("change", applyFilter);
document.getElementById("export").addEventListener("click", download);
document.getElementById("copy").addEventListener("click", async () => {{
  const text = csvText();
  try {{ await navigator.clipboard.writeText(text); document.getElementById("copy").textContent = "Copied"; }}
  catch (e) {{ window.prompt("Copy this CSV:", text); }}
  setTimeout(() => document.getElementById("copy").textContent = "Copy CSV", 1500);
}});
document.getElementById("reset").addEventListener("click", () => {{
  if (!confirm("Clear every pick in this browser?")) return;
  picks = {{}}; save(); refresh();
}});
refresh();
</script>
</body>
</html>
"""
    os.makedirs(CANDIDATE_ROOT, exist_ok=True)
    tmp = REVIEW_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(template)
    os.replace(tmp, REVIEW_PATH)
    return REVIEW_PATH


def _fit_image(path, box):
    try:
        with Image.open(path) as source:
            image = source.convert("RGB")
            image.thumbnail(box, Image.LANCZOS)
            canvas = Image.new("RGB", box, (248, 250, 252))
            canvas.paste(image, ((box[0] - image.width) // 2, (box[1] - image.height) // 2))
            return canvas
    except Exception:
        return Image.new("RGB", box, (226, 232, 240))


def _wrap_text(draw, text, font, width, max_lines=3):
    words = str(text or "").split()
    lines, current = [], ""
    for word in words:
        candidate = (current + " " + word).strip()
        if draw.textlength(candidate, font=font) <= width or not current:
            current = candidate
        else:
            lines.append(current)
            current = word
        if len(lines) >= max_lines:
            break
    if current and len(lines) < max_lines:
        lines.append(current)
    if len(lines) >= max_lines and len(words) > len(" ".join(lines).split()):
        lines[-1] = lines[-1][:max(1, len(lines[-1]) - 1)] + "…"
    return lines


def write_contact_sheets(metas, per_sheet=5):
    """Create labelled contact sheets so the whole batch is easy to scan."""
    os.makedirs(SHEET_DIR, exist_ok=True)
    by_cat = {}
    for meta in metas:
        by_cat.setdefault(meta["part"]["cat"], []).append(meta)
    written = []
    for cat in CATEGORY_ORDER:
        group = by_cat.get(cat) or []
        for page, start in enumerate(range(0, len(group), per_sheet), start=1):
            chunk = group[start:start + per_sheet]
            width, label_w, cell_w, cell_h, row_h = 1660, 360, 215, 170, 210
            height = 80 + row_h * len(chunk)
            sheet = Image.new("RGB", (width, height), (15, 23, 42))
            draw = ImageDraw.Draw(sheet)
            title_font = og_image._font(30, True)
            title_small = og_image._font(18)
            name_font = og_image._font(19, True)
            meta_font = og_image._font(14)
            id_font = og_image._font(16, True)
            draw.text((30, 22), f"{CAT_LABELS.get(cat, cat)} image candidates", font=title_font, fill=(241, 245, 249))
            draw.text((width - 300, 32), f"page {page}", font=title_small, fill=(148, 163, 184))
            for row, meta in enumerate(chunk):
                part = meta["part"]
                top = 80 + row * row_h
                draw.rounded_rectangle((20, top, width - 20, top + row_h - 12),
                                       radius=12, fill=(22, 34, 52), outline=(42, 58, 82))
                name_y = top + 14
                for line in _wrap_text(draw, part["name"], name_font, label_w - 50, max_lines=4):
                    draw.text((38, name_y), line, font=name_font, fill=(238, 244, 255))
                    name_y += 24
                draw.text((38, name_y + 4), f"{CAT_LABELS.get(cat, cat)} · {part.get('slug', '')[:38]}",
                          font=meta_font, fill=(148, 163, 184))
                candidates = meta.get("candidates") or []
                for col, cand in enumerate(candidates[:6]):
                    x = label_w + 8 + col * cell_w
                    y = top + 12
                    thumb_path = os.path.join(CANDIDATE_ROOT, cat, part["slug"], cand["id"] + ".jpg")
                    sheet.paste(_fit_image(thumb_path, (cell_w - 20, cell_h)), (x, y))
                    draw.rounded_rectangle((x, y, x + 52, y + 25), radius=5, fill=(37, 99, 235))
                    draw.text((x + 9, y + 4), cand["id"], font=id_font, fill=(255, 255, 255))
                    color = (52, 211, 153) if cand.get("confidence") == "high" else (251, 191, 36)
                    draw.text((x + 58, y + 5), cand.get("source", "")[:18], font=meta_font, fill=color)
                    draw.text((x + 2, y + cell_h + 3),
                              (cand.get("title") or "")[:23], font=meta_font, fill=(203, 213, 225))
                if not candidates:
                    draw.text((label_w + 20, top + 40), "no candidates", font=meta_font, fill=(148, 163, 184))
            out = os.path.join(SHEET_DIR, f"{cat}-{page:02d}.jpg")
            sheet.save(out, "JPEG", quality=88, optimize=True)
            written.append(out)
    return written


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(description="Gather candidate product images for review.")
    parser.add_argument("--names", help="CSV or text file of part names (optional).")
    parser.add_argument("--cat", action="append", default=[],
                        help="Category to include from the catalog (repeatable).")
    parser.add_argument("--category", help="Default category for --names rows without one.")
    parser.add_argument("--limit", type=int, default=None,
                        help="Parts per category from the catalog, or total parts with --names "
                             "(default 6 from the catalog, all names on the list).")
    parser.add_argument("--per-part", type=int, default=DEFAULT_PER_PART, help="Candidate photos per part.")
    parser.add_argument("--region", default="us", help="Price snapshot region (default us).")
    parser.add_argument("--sources", default="page,newegg,bing",
                        help="Comma-separated: page,newegg,amazon,bing (Amazon is optional; "
                             "it rate-limits bulk requests).")
    parser.add_argument("--force", action="store_true", help="Re-fetch even when a part folder exists.")
    parser.add_argument("--dry-run", action="store_true", help="Print the target list and queries only.")
    parser.add_argument("--review-only", action="store_true",
                        help="Rebuild the manifest, gallery and contact sheets without fetching.")
    parser.add_argument("--no-sheets", action="store_true", help="Do not write contact sheets.")
    parser.add_argument("--open", action="store_true", help="Open the review gallery when finished.")
    parser.add_argument("--delay", type=float, default=DEFAULT_DELAY, help="Seconds between page requests.")
    parser.add_argument("--timeout", type=float, default=25, help="HTTP timeout in seconds.")
    parser.add_argument("--all", action="store_true", help="Do not apply current-part quality filters.")
    args = parser.parse_args(argv)

    if args.review_only:
        metas = collect_metas()
        write_manifest(metas)
        write_review(metas)
        if not args.no_sheets:
            write_contact_sheets(metas)
        print(f"Rebuilt review for {len(metas)} parts -> {os.path.relpath(REVIEW_PATH, ROOT)}")
        return 0

    categories = [c.strip().lower() for c in args.cat if c.strip()] or None
    if categories:
        bad = [c for c in categories if c not in CAT_LABELS]
        if bad:
            parser.error("unknown category: " + ", ".join(bad))
    sources = [s.strip().lower() for s in args.sources.split(",") if s.strip()]
    bad_sources = [s for s in sources if s not in ("page", "newegg", "amazon", "bing")]
    if bad_sources:
        parser.error("unknown source: " + ", ".join(bad_sources))
    limit = args.limit if args.limit is not None else (0 if args.names else 6)
    if args.names:
        parts = load_names_file(args.names, default_cat=args.category, limit=limit)
    else:
        parts = load_catalog_parts(args.region, categories, limit, include_all=args.all)

    if not parts:
        print("No parts selected. Try --names or --cat gpu.")
        return 1
    print(f"Gathering images for {len(parts)} part(s).")
    for part in parts:
        print(f"  [{part['cat']}] {part['name']}\n    query: {part['query']}")
    if args.dry_run:
        return 0

    harvester = Harvester(sources, timeout=args.timeout, delay=args.delay)
    for index, part in enumerate(parts, start=1):
        print(f"[{index}/{len(parts)}] {part['name']}")
        try:
            gather_part(part, harvester, args.per_part, force=args.force)
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            print(f"  ! skipped: {type(exc).__name__}: {exc}")

    metas = collect_metas()
    write_manifest(metas)
    write_review(metas)
    if not args.no_sheets:
        write_contact_sheets(metas)
    total = sum(len(m.get("candidates") or []) for m in metas)
    print(f"\n{len(metas)} parts, {total} candidates -> {os.path.relpath(CANDIDATE_ROOT, ROOT)}")
    print(f"Review: {os.path.relpath(REVIEW_PATH, ROOT)}")
    if not args.no_sheets:
        print(f"Sheets: {os.path.relpath(SHEET_DIR, ROOT)}")
    if args.open:
        webbrowser.open("file:///" + REVIEW_PATH.replace("\\", "/"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
