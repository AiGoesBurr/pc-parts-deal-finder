"""Optional live Newegg price check for the build calculator.

This module is a *quote* layer, never a catalog writer. It uses Newegg's public
AI-skill MCP endpoints to look up matching listings for the parts already
selected in our build calculator:

* ``product-search`` supplies current listing prices and descriptions.
* ``ext-pc-builder`` supplies DIY stock status for an item number.

The feature is opt-in through ``NEWEGG_LIVE_QUOTE``. Failures and slow responses
are swallowed so the Build page always falls back to our own estimates.
"""

import html
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from urllib.parse import quote as urlquote

import requests

PRODUCT_SEARCH_ENDPOINT = "https://apis.newegg.com/ex-mcp/endpoint/product-search"
BUILDER_ENDPOINT = "https://apis.newegg.com/ex-mcp/endpoint/ext-pc-builder"
PRODUCT_SEARCH_TOOL = "newegg product search"
BUILDER_TOOL = "search_3"
TIMEOUT = (3.05, 8)
CACHE_SECONDS = 30 * 60
MAX_CACHE = 128
MAX_PARTS = 8

PRODUCT_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    "User-Agent": "pcparts-deal-finder/1.0",
}
BUILDER_HEADERS = {
    **PRODUCT_HEADERS,
    "x-skill": "newegg-pc-compatibility-checker",
}

CATEGORY_ORDER = ("cpu", "gpu", "motherboard", "memory", "storage", "psu", "case", "cooler")
CATEGORY_LABELS = {
    "cpu": "CPU",
    "gpu": "GPU",
    "motherboard": "Motherboard",
    "memory": "Memory",
    "storage": "Storage",
    "psu": "Power Supply",
    "case": "Case",
    "cooler": "CPU Cooler",
}
SUBCATEGORIES = {
    "cpu": ("343",),
    "motherboard": ("22", "280"),
    "memory": ("147",),
    "gpu": ("48",),
    "case": ("7",),
    "psu": ("58",),
    "storage": ("636", "14"),
    "cooler": ("574", "575"),
}
MAX_PRICE = {
    "cpu": 3000,
    "gpu": 6000,
    "motherboard": 2000,
    "memory": 2000,
    "storage": 2500,
    "psu": 1200,
    "case": 1200,
    "cooler": 600,
}
STOCK_LABELS = {
    "in_stock": "In stock",
    "out_of_stock": "Out of stock",
    "unknown": "Stock not confirmed",
}

# Words that show up in nearly every listing and therefore do not identify a
# model on their own.
GENERIC_TOKENS = {
    "a", "an", "and", "at", "by", "for", "from", "in", "internal", "of", "on",
    "or", "the", "to", "up", "with", "w", "gb", "tb", "mb", "mm", "inch",
    "inches", "black", "white", "gray", "grey", "silver", "blue", "red",
    "new", "retail", "box", "pack", "kit", "series", "model", "version",
    "desktop", "laptop", "notebook", "computer", "pc", "gaming", "game",
    "processor", "cpu", "gpu", "graphics", "card", "video", "motherboard",
    "mainboard", "memory", "ram", "storage", "drive", "ssd", "hdd", "nvme",
    "sata", "pcie", "pci", "express", "atx", "matx", "micro", "mini", "itx",
    "tower", "case", "power", "supply", "psu", "cooler", "cooling", "fan",
    "heatsink", "watt", "watts", "plus", "certified", "compatible", "low",
    "noise", "modular", "fully", "semi", "non", "rgb", "wired", "wireless",
    "ddr", "ddr2", "ddr3", "ddr4", "ddr5", "so", "dimm", "udimm", "sodimm",
    "ecc", "registered", "unbuffered", "non-ecc", "capacity", "speed",
    "read", "write", "upgrade", "profile", "height", "length", "color",
}
BRAND_TOKENS = {
    "amd", "intel", "nvidia", "geforce", "radeon", "arc", "ryzen", "core",
    "asrock", "asus", "msi", "gigabyte", "aorus", "evga", "zotac", "sapphire",
    "powercolor", "xfx", "pny", "kingston", "samsung", "crucial", "corsair",
    "gskill", "g-skill", "teamgroup", "team", "adata", "seagate", "western",
    "digital", "wd", "sandisk", "sk", "hynix", "micron", "startech", "hec",
    "thermaltake", "cooler", "master", "nzxt", "fractal", "design", "lian",
    "li", "be", "quiet", "seasonic", "super", "flower", "silverstone",
    "phanteks", "noctua", "arctic", "deepcool", "montech", "hyte", "rosewill",
    "abs", "cyberpowerpc", "ibuypower", "dell", "hp", "lenovo", "acer",
}
MODEL_WORDS = {
    "xt", "xtx", "ti", "super", "gre", "pro", "plus", "ultra", "max", "evo",
    "prime", "oc", "gaming", "gold", "platinum", "bronze", "titanium",
}
QUALIFIERS = ("xt", "xtx", "ti", "super", "gre")
VARIANT_QUALIFIERS_BY_CATEGORY = {
    "memory": {
        "rgb", "lpx", "pro", "plus", "max", "lite", "v2", "v3", "elite",
        "titanium", "white",
    },
    "storage": {"pro", "evo", "plus", "max", "lite", "se", "v2", "v3"},
    # "plus" is omitted for PSU because almost every listing says "80 PLUS".
    "psu": {"pro", "max", "evo", "ii", "iii", "v2", "v3", "se", "white"},
    "motherboard": {
        "wifi", "wifi6", "wifi6e", "wifi7", "ax", "ac", "hes", "ice", "ii",
        "v2", "v3", "plus", "pro", "max", "compact", "pz", "csm", "white",
        "btf", "x3d",
    },
    "case": {
        "plus", "compact", "xl", "lite", "max", "evo", "v2", "v3", "mesh",
        "air", "flow", "argb", "rgb", "matrix", "momentum", "edition", "wood",
        "white", "2025",
    },
}
PREBUILT_JUNK = (
    "desktop pc", "gaming pc", "gaming desktop", "desktop computer",
    "gaming computer", "prebuilt", "pre-built", "complete pc", "pc build",
    "refurbished", "renewed", "server", "workstation",
)
JUNK_BY_CATEGORY = {
    "cpu": PREBUILT_JUNK + ("laptop", "notebook", "motherboard", "cpu cooler", "heatsink"),
    "gpu": PREBUILT_JUNK + (
        "laptop", "notebook", "water block", "gpu support", "bracket", "cable",
        "dock", "enclosure",
    ),
    "motherboard": PREBUILT_JUNK + ("laptop", "notebook"),
    "memory": PREBUILT_JUNK + (
        "laptop", "notebook", "graphics card", "ecc registered",
    ),
    "storage": PREBUILT_JUNK + ("laptop", "notebook", "enclosure", "dock"),
    "psu": PREBUILT_JUNK + ("laptop", "notebook", "ups", "battery", "surge"),
    "case": PREBUILT_JUNK + ("laptop", "notebook", "rackmount", "case fan"),
    "cooler": PREBUILT_JUNK + ("laptop", "notebook", "case fan", "thermal paste"),
}

_LOCK = threading.RLock()
_CACHE = {}
logger = logging.getLogger(__name__)


def enabled():
    return (os.environ.get("NEWEGG_LIVE_QUOTE") or "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _clean_name(value):
    text = html.unescape(str(value or ""))
    text = "".join(ch if ord(ch) >= 32 else " " for ch in text)
    return " ".join(text.split())[:240]


def _number(value):
    if value is None or value == "":
        return None
    try:
        number = float(str(value).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError, OverflowError):
        return None
    if number != number or number == float("inf"):
        return None
    return round(number, 2) if number >= 0 else None


def _tokens(text):
    value = re.sub(r"(\d+(?:\.\d+)?)\s*(gb|tb|w)\b", r"\1\2", str(text or "").lower())
    return re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", value)


def _capacity_gb(text):
    # Strip memory-bandwidth units (e.g. 456Gb/s, 1792GB/s, 1.8TB/s) before
    # looking for capacity; \b matches after B before /.
    cleaned = re.sub(
        r"\d+(?:\.\d+)?\s*(?:gb|tb)\s*(?:/\s*s|ps)\b",
        " ",
        str(text or ""),
        flags=re.I,
    )
    values = []
    for number, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(gb|tb)\b", cleaned, re.I):
        try:
            amount = float(number)
        except ValueError:
            continue
        values.append(amount * 1000 if unit.lower() == "tb" else amount)
    return max(values) if values else None


def _cas_timing(text):
    match = re.search(r"\bcl[\s\-]*(\d{1,2})\b", str(text or ""), re.I)
    return int(match.group(1)) if match else None


def _wattage(text):
    values = []
    for number in re.findall(r"(?<![a-z0-9])(\d{3,4})\s*w\b", str(text or ""), re.I):
        try:
            values.append(float(number))
        except ValueError:
            continue
    return max(values) if values else None


def _modules(text):
    match = re.search(
        r"(\d+)\s*[x×]\s*(\d+(?:\.\d+)?)\s*gb\b",
        str(text or ""), re.I,
    )
    return (int(match.group(1)), float(match.group(2))) if match else None


def _memory_type(text):
    lowered = str(text or "").lower()
    match = re.search(r"\b(ddr[45]|pc[45])\b", lowered)
    if not match:
        return None
    value = match.group(1)
    return "DDR" + value[-1]


def _storage_interface(text):
    lowered = str(text or "").lower()
    if re.search(r"\bsas\b", lowered):
        return "SAS"
    if re.search(r"\bsata\b", lowered):
        return "SATA"
    if "nvme" in lowered or "m.2" in lowered or "pcie" in lowered or "pci-e" in lowered:
        return "PCIE"
    return None


def _storage_form_factor(text):
    lowered = str(text or "").lower()
    if "m.2" in lowered:
        return "M.2"
    if re.search(r"\b3\.5\b", lowered):
        return "3.5"
    if re.search(r"\b2\.5\b", lowered):
        return "2.5"
    return None


def _required_tokens(query):
    required = set()
    for token in _tokens(query):
        if token in GENERIC_TOKENS:
            continue
        if "-" in token:
            required.add(token)
            continue
        if any(ch.isdigit() for ch in token):
            if len(token) >= 3 or any(ch.isalpha() for ch in token):
                required.add(token)
            continue
        if token in BRAND_TOKENS or token in MODEL_WORDS:
            required.add(token)
    return required


def _token_present(token, tokens):
    if token in tokens:
        return True
    # Treat "PRO-650G" as present when a listing writes "PRO 650G".
    parts = [part for part in token.replace("-", " ").split() if part]
    return bool(parts) and all(part in tokens for part in parts)


def _price(product):
    if not isinstance(product, dict):
        return None
    price = product.get("Price")
    if isinstance(price, dict):
        for key in ("FinalPrice", "UnitCost", "CurrentPriceText"):
            value = _number(price.get(key))
            if value is not None and value > 0:
                return value
    return _number(product.get("UnitCost"))


def _matches(category, query, product):
    if not isinstance(product, dict) or product.get("IsRefurbished"):
        return False
    description = _clean_name(product.get("WebDescription") or product.get("ViewDescription"))
    if not description:
        return False
    lowered = description.lower()
    for junk in JUNK_BY_CATEGORY.get(category, ()):
        if junk in lowered:
            return False
    price = _price(product)
    if price is None or price <= 0 or price > MAX_PRICE.get(category, 100000):
        return False
    description_tokens = set(_tokens(description))
    required = _required_tokens(query)
    if not required:
        return False
    for token in required:
        if not _token_present(token, description_tokens):
            return False
    query_tokens = set(_tokens(query))
    query_token_list = _tokens(query)
    description_token_list = _tokens(description)
    for qualifier in QUALIFIERS:
        if qualifier in description_tokens and qualifier not in query_tokens:
            return False
    variant_words = VARIANT_QUALIFIERS_BY_CATEGORY.get(category, ())
    if variant_words:
        for index in range(len(description_token_list) - 1):
            previous = description_token_list[index]
            following = description_token_list[index + 1]
            if (following in variant_words
                    and following not in query_tokens
                    and (previous in required or previous in query_tokens)):
                return False
    if category == "memory":
        q_type, p_type = _memory_type(query), _memory_type(description)
        if q_type and p_type != q_type:
            return False
        q_cap, p_cap = _capacity_gb(query), _capacity_gb(description)
        if q_cap is not None and p_cap != q_cap:
            return False
        q_cl, p_cl = _cas_timing(query), _cas_timing(description)
        if q_cl is not None and p_cl != q_cl:
            return False
        q_modules, p_modules = _modules(query), _modules(description)
        if q_modules is not None and p_modules != q_modules:
            return False
    elif category == "storage":
        q_cap, p_cap = _capacity_gb(query), _capacity_gb(description)
        if q_cap is not None and p_cap != q_cap:
            return False
        q_if, p_if = _storage_interface(query), _storage_interface(description)
        if q_if and p_if != q_if:
            return False
        q_ff, p_ff = _storage_form_factor(query), _storage_form_factor(description)
        if q_ff and p_ff != q_ff:
            return False
    elif category == "gpu":
        q_cap, p_cap = _capacity_gb(query), _capacity_gb(description)
        if q_cap is not None and p_cap != q_cap:
            return False
    elif category == "psu":
        q_w, p_w = _wattage(query), _wattage(description)
        if q_w is not None and p_w != q_w:
            return False
    return True


def _pick_product(category, query, products):
    candidates = []
    for product in products or []:
        if _matches(category, query, product):
            candidates.append((_price(product), product))
    if not candidates:
        return None
    return min(candidates, key=lambda pair: pair[0])[1]


def _post(url, payload, headers):
    response = requests.post(url, headers=headers, json=payload, timeout=TIMEOUT)
    response.raise_for_status()
    content_type = (response.headers.get("Content-Type") or "").lower()
    if "text/event-stream" in content_type:
        result = None
        for line in response.text.splitlines():
            if not line.startswith("data:"):
                continue
            try:
                result = json.loads(line[5:].strip())
            except ValueError:
                continue
        if result is None:
            raise ValueError("MCP returned no JSON event")
        return result
    return response.json()


def _rpc(url, tool_name, arguments, headers):
    payload = {
        "jsonrpc": "2.0",
        "id": "pcparts-quote",
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    response = _post(url, payload, headers)
    if not isinstance(response, dict):
        raise ValueError("MCP returned an unexpected response")
    if response.get("error"):
        raise RuntimeError(str(response["error"])[:300])
    result = response.get("result")
    if not isinstance(result, dict):
        raise ValueError("MCP returned no result")
    if result.get("isError"):
        raise RuntimeError("MCP tool returned an error")
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    for block in result.get("content") or []:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        try:
            parsed = json.loads(block.get("text") or "")
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return result


def _product_search(query):
    result = _rpc(
        PRODUCT_SEARCH_ENDPOINT,
        PRODUCT_SEARCH_TOOL,
        {"query": query, "page": 1},
        PRODUCT_HEADERS,
    )
    products = result.get("products") if isinstance(result, dict) else None
    return products if isinstance(products, list) else []


def _stock_for_item(item_number, category):
    for subcategory in SUBCATEGORIES.get(category, ()):
        try:
            result = _rpc(
                BUILDER_ENDPOINT,
                BUILDER_TOOL,
                {
                    "businessId": 2,
                    "company": 1,
                    "subcategoryId": subcategory,
                    "innerKeyword": item_number,
                    "country": "USA",
                    "currencyCode": "USD",
                    "page": 1,
                    "rows": 5,
                },
                BUILDER_HEADERS,
            )
        except Exception as exc:
            logger.debug("Newegg stock lookup failed for %s: %s", item_number, exc)
            continue
        items = ((result.get("adaptationItems") or {}).get("items") or [])
        for item in items:
            if str(item.get("itemNumber") or "") != item_number:
                continue
            stock = item.get("diyStock")
            if stock is True:
                return "in_stock"
            if stock is False:
                return "out_of_stock"
            return "unknown"
    return "unknown"


def _item_url(item_number):
    encoded = urlquote(item_number, safe="-._~")
    return (
        f"https://www.newegg.com/p/{encoded}?Item={encoded}"
        "&utm_source=pc-parts-deal-finder&utm_medium=referral"
        "&utm_campaign=build-live-quote"
    )


def _unmatched_item(category, part):
    return {
        "category": category,
        "label": CATEGORY_LABELS.get(category, category.title()),
        "name": part.get("name") or "",
        "catalog_price": _number(part.get("catalog_price")),
        "matched": False,
        "price": None,
        "difference": None,
        "stock": "unknown",
        "stock_label": STOCK_LABELS["unknown"],
        "item_number": None,
        "url": None,
        "description": None,
    }


def _quote_part(category, part):
    name = part["name"]
    query = part.get("query") or name
    catalog_price = _number(part.get("catalog_price"))
    item = _unmatched_item(category, part)
    try:
        products = _product_search(query)
        product = _pick_product(category, query, products)
    except Exception as exc:
        logger.warning("Newegg price lookup failed for %s: %s", category, exc)
        return item
    if not product:
        return item
    price = _price(product)
    item_number = _clean_name(product.get("ItemNumber"))[:40]
    if price is None or not item_number:
        return item
    stock = _stock_for_item(item_number, category)
    difference = None
    if catalog_price is not None:
        difference = round(price - catalog_price, 2)
    item.update({
        "matched": True,
        "price": price,
        "difference": difference,
        "stock": stock,
        "stock_label": STOCK_LABELS.get(stock, STOCK_LABELS["unknown"]),
        "item_number": item_number,
        "url": _item_url(item_number),
        "description": _clean_name(
            product.get("WebDescription") or product.get("ViewDescription")
        )[:300],
    })
    return item


def _capacity_label(capacity_gb):
    capacity = _number(capacity_gb)
    if capacity is None or capacity <= 0:
        return None
    if capacity >= 1000 and capacity % 1000 == 0:
        return f"{int(capacity // 1000)}TB"
    return f"{capacity:g}GB"


def query_for_part(category, row):
    """Build a search query from a catalog row without inventing model names."""
    if not isinstance(row, dict):
        return ""
    name = _clean_name(row.get("name"))
    if not name:
        return ""
    if category == "memory":
        module_type = _clean_name(row.get("module_type"))
        capacity = _number(row.get("capacity_gb"))
        bits = [name, module_type]
        if capacity:
            bits.append(f"{int(capacity)}GB")
        modules = _number(row.get("modules"))
        module_size = _number(row.get("module_size_gb"))
        if modules and module_size:
            bits.append(f"{int(modules)} x {module_size:g}GB")
        return " ".join(bit for bit in bits if bit)
    if category == "storage":
        bits = [name]
        label = _capacity_label(row.get("capacity_gb"))
        if label:
            bits.append(label)
        interface = _clean_name(row.get("interface"))
        form_factor = _clean_name(row.get("form_factor"))
        if interface:
            bits.append(interface)
        if form_factor:
            bits.append(form_factor)
        return " ".join(bit for bit in bits if bit)
    if category == "psu":
        wattage = _number(row.get("wattage"))
        return f"{name} {int(wattage)}W" if wattage else name
    return name


def _normalize_parts(parts):
    if not isinstance(parts, dict):
        return {}
    normalized = {}
    for category, raw in parts.items():
        if category not in CATEGORY_ORDER:
            continue
        if isinstance(raw, dict):
            name = _clean_name(raw.get("name"))
            query = _clean_name(raw.get("query") or name)
            catalog_price = _number(raw.get("catalog_price") or raw.get("price"))
        else:
            name = _clean_name(raw)
            query = name
            catalog_price = None
        if not name or not query:
            continue
        normalized[category] = {
            "name": name,
            "query": query,
            "catalog_price": catalog_price,
        }
        if len(normalized) >= MAX_PARTS:
            break
    return normalized


def _with_budget(result, budget, use_case):
    clone = dict(result)
    clone["items"] = [dict(item) for item in result.get("items") or []]
    if budget is not None:
        try:
            budget_value = float(budget)
        except (TypeError, ValueError):
            budget_value = None
        if budget_value is not None and 0 < budget_value <= 100000:
            clone["budget"] = round(budget_value, 2)
            clone["budget_difference"] = round(
                budget_value - clone.get("estimated_total", 0), 2
            )
        else:
            clone["budget"] = None
            clone["budget_difference"] = None
    else:
        clone["budget"] = None
        clone["budget_difference"] = None
    clone["use_case"] = use_case if use_case in {"gaming", "productivity", "general"} else "gaming"
    return clone


def quote(parts, budget=None, use_case="gaming"):
    """Return a cached live quote, or ``None`` when no exact match is available."""
    if not enabled():
        return None
    normalized = _normalize_parts(parts)
    if not normalized:
        return None
    key = tuple(sorted(
        (
            category, part["name"].lower(), part["query"].lower(),
            part.get("catalog_price"),
        )
        for category, part in normalized.items()
    ))
    now = time.time()
    with _LOCK:
        cached = _CACHE.get(key)
        if cached and now - cached[0] < CACHE_SECONDS:
            return _with_budget(cached[1], budget, use_case)

    items = []
    pool = ThreadPoolExecutor(max_workers=min(6, len(normalized)))
    futures = {
        pool.submit(_quote_part, category, part): category
        for category, part in normalized.items()
    }
    done, not_done = wait(futures, timeout=15)
    for future in done:
        category = futures[future]
        try:
            items.append(future.result())
        except Exception as exc:
            logger.warning("Newegg quote worker failed for %s: %s", category, exc)
            items.append(_unmatched_item(category, normalized[category]))
    for future in not_done:
        future.cancel()
        items.append(_unmatched_item(futures[future], normalized[futures[future]]))
    pool.shutdown(wait=False, cancel_futures=True)
    items.sort(key=lambda item: CATEGORY_ORDER.index(item["category"]))
    matched = [item for item in items if item.get("matched")]
    if not matched:
        return None
    live_subtotal = round(sum(item["price"] for item in matched), 2)
    matched_catalog_subtotal = round(
        sum(item.get("catalog_price") or 0 for item in matched), 2
    )
    catalog_total = round(
        sum(item.get("catalog_price") or 0 for item in items), 2
    )
    estimated_total = round(
        live_subtotal
        + sum(
            item.get("catalog_price") or 0
            for item in items
            if not item.get("matched")
        ),
        2,
    )
    stock_counts = {"in_stock": 0, "out_of_stock": 0, "unknown": 0}
    for item in items:
        stock_counts[item.get("stock", "unknown")] = (
            stock_counts.get(item.get("stock", "unknown"), 0) + 1
        )
    all_matched = len(matched) == len(items)
    if all_matched:
        note = "Live Newegg prices for all selected parts."
        if stock_counts.get("unknown"):
            note += " Stock is confirmed where Newegg reports it."
        else:
            note = "Live Newegg prices and stock for all selected parts."
    else:
        note = (
            f"Live Newegg prices for {len(matched)} of {len(items)} parts. "
            "Parts without an exact match use our catalog estimate."
        )
    if stock_counts.get("out_of_stock"):
        note += " Newegg shows one or more selected parts out of stock."
    note += " Prices and availability can change before checkout."
    result = {
        "ok": True,
        "items": items,
        "matched_count": len(matched),
        "parts_count": len(items),
        "all_matched": all_matched,
        "live_subtotal": live_subtotal,
        "matched_catalog_subtotal": matched_catalog_subtotal,
        "estimated_total": estimated_total,
        "catalog_total": catalog_total,
        "difference": round(estimated_total - catalog_total, 2),
        "stock": stock_counts,
        "currency": "USD",
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "source": "Newegg product search",
        "note": note,
    }
    with _LOCK:
        _CACHE[key] = (now, result)
        if len(_CACHE) > MAX_CACHE:
            oldest = sorted(
                _CACHE.items(), key=lambda pair: pair[1][0]
            )[:len(_CACHE) - MAX_CACHE]
            for old_key, _ in oldest:
                _CACHE.pop(old_key, None)
    return _with_budget(result, budget, use_case)
