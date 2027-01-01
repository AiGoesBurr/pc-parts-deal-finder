"""Refresh catalog part prices from public Newegg product-search listings.

This is a maintainer script, separate from request handling. It uses the same
public Newegg product-search endpoint as the optional build-page quote layer
(``newegg_quote``) to update ``datasets/modern_parts.json``.

Scope:
  * CPUs: fetch a bounded pool of current Newegg CPU listings, update matching
    overrides, and prune stale override rows that no longer have a live Newegg
    listing so the fresh PassMark price is used instead.
  * GPUs: refresh current eligible desktop overrides in ``gpu_prices`` (and
    remove stale lower-price overrides for the same model in both Newegg and
    PCPartPicker override lists).
  * Memory, storage, PSU, motherboard and case: fetch a bounded pool of current
    Newegg listings for category/brand queries, strictly match products to
    eligible curated rows by brand, model phrase, capacity/VRAM/wattage/socket/
    form factor, and update the matching rows directly.
  * Lookup failures, ambiguous variants and implausible price jumps are skipped
    and reported. Catalog-wide affiliate pricing still belongs in
    ``RETAILER_FEED_URLS`` when you have a feed.

Usage:
    python scripts/update_catalog_prices.py
    python scripts/update_catalog_prices.py --apply
    python scripts/update_catalog_prices.py --categories memory,storage --apply
    python scripts/update_catalog_prices.py --workers 6 --report prices.json
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import cache  # noqa: E402
import newegg_quote  # noqa: E402
import ranking  # noqa: E402

DATASET_PATH = os.path.join(ROOT, "datasets", "modern_parts.json")
DEFAULT_WORKERS = 6
LOOKUP_ATTEMPTS = 2
MAX_RATIO_INCREASE = 4.0
MIN_RATIO_DECREASE = 0.25
OVERRIDE_CATEGORIES = ("cpu", "gpu")
CATALOG_CATEGORIES = ("memory", "storage", "psu", "motherboard", "case")
ALL_CATEGORIES = OVERRIDE_CATEGORIES + CATALOG_CATEGORIES
DEFAULT_POOL_PAGES = 5
STALE_OVERRIDE_HOURS = 48
CPU_OVERRIDE_LISTS = ("cpu_prices", "pcpp_cpu_prices")
CPU_JUNK_RE = re.compile(
    r"\b(?:prebuilt|pre-built|desktop\s+pc|gaming\s+pc|gaming\s+desktop|"
    r"desktop\s+computer|gaming\s+computer|complete\s+pc|pc\s+build|mini\s+pc|"
    r"mini-pc|all-in-one|all\s+in\s+one|laptop|notebook|mobile|motherboard|"
    r"system|thinkcentre|thinkstation|optiplex|prodesk|elitedesk|ideacentre|"
    r"legion|nuc|windows)\b"
)
CPU_TERMS_RE = re.compile(r"\b(?:processor|cpu|socket|lga|am4|am5)\b")
GENERIC_MODEL_TOKENS = {
    "atx", "psu", "power", "supply", "desktop", "computer", "case",
    "motherboard", "cpu", "gpu", "memory", "ram", "ssd", "hdd", "nvme",
    "modular", "gold", "bronze", "platinum", "silver", "titanium", "watt",
    "watts", "w",
}


def _parse_memory_speed_mhz(text):
    value = str(text or "")
    match = re.search(r"\b(\d{4,5})\s*(?:mt/s|mhz)\b", value, re.I)
    if match:
        return int(match.group(1))
    match = re.search(r"\bddr[2-5][\s\-/]*(\d{3,5})\b", value, re.I)
    if match:
        return int(match.group(1))
    match = re.search(r"\bpc[2-5][\s\-/]*(\d{4,5})\b", value, re.I)
    if match:
        return int(match.group(1)) // 8
    return None


def _parse_cas_timing(text):
    match = re.search(r"\bcl[\s\-]*(\d{1,2})\b", str(text or ""), re.I)
    return int(match.group(1)) if match else None


def _parse_memory_modules(text):
    match = re.search(
        r"\(?\s*(\d+)\s*[x×]\s*(\d+(?:\.\d+)?)\s*gb\b",
        str(text or ""),
        re.I,
    )
    if not match:
        return None
    try:
        return int(match.group(1)), float(match.group(2))
    except ValueError:
        return None


def _has_unrequested_variant(req, product_info):
    """Reject listings whose model phrase is extended by an unrequested variant."""
    run = req.get("model_tokens") or []
    tokens = product_info.get("token_list") or []
    row_tokens = req.get("row_tokens") or set(run)
    variants = newegg_quote.VARIANT_QUALIFIERS_BY_CATEGORY.get(req["category"], ())
    span = len(run)
    if not span or span > len(tokens):
        return False
    for index in range(len(tokens) - span + 1):
        if tokens[index:index + span] != run:
            continue
        nxt = index + span
        if nxt < len(tokens):
            candidate = tokens[nxt]
            if candidate in variants and candidate not in row_tokens:
                return True
    return False
CPU_QUERIES = [
    "CPU processor", "AMD Ryzen processor", "Intel Core processor",
    "Ryzen 5 CPU", "Ryzen 7 CPU", "Ryzen 9 CPU",
    "Core i5 CPU", "Core i7 CPU", "Core i9 CPU",
    "Intel Core Ultra CPU", "AMD Ryzen 5 processor",
    "AMD Ryzen 7 processor", "AMD Ryzen 9 processor",
    "Intel Core i5 processor", "Intel Core i7 processor", "Intel Core i9 processor",
]
CATALOG_QUERIES = {
    "memory": [
        "DDR5 desktop memory", "DDR4 desktop memory", "DDR5 32GB desktop",
        "DDR5 16GB desktop", "DDR4 32GB desktop", "DDR4 16GB desktop",
        "Corsair Vengeance DDR5", "G.SKILL DDR5", "Kingston DDR5",
        "Teamgroup DDR5",
    ],
    "storage": [
        "internal SSD NVMe", "internal SSD SATA", "M.2 NVMe SSD",
        "2.5 SATA SSD", "Samsung SSD", "Crucial SSD", "Kingston SSD",
        "WD SSD", "Teamgroup SSD", "PCIe 5.0 SSD",
    ],
    "psu": [
        "power supply", "ATX 3.1 power supply", "850W power supply",
        "750W power supply", "1000W power supply", "650W power supply",
        "Corsair power supply", "MSI power supply", "ASRock power supply",
        "Montech power supply",
    ],
    "motherboard": [
        "motherboard", "AM5 motherboard", "AM4 motherboard", "B550 motherboard",
        "B650 motherboard", "B850 motherboard", "X870 motherboard",
        "Z790 motherboard", "ASUS motherboard", "MSI motherboard",
    ],
    "case": [
        "PC case", "ATX PC case", "Micro ATX case", "Mini ITX case",
        "mid tower case", "Fractal Design case", "Lian Li case", "NZXT case",
        "Phanteks case", "Corsair case",
    ],
}


def _capacity_from_name(name):
    matches = re.findall(r"(\d+)\s*GB\b", str(name or ""), re.I)
    if not matches:
        return None
    try:
        return int(matches[-1])
    except ValueError:
        return None


def _existing_gpu_vrams(modern_parts, key):
    vrams = set()
    for list_key in ("gpu_prices", "pcpp_gpu_prices"):
        for entry in modern_parts.get(list_key) or []:
            if not isinstance(entry, dict) or entry.get("key") != key:
                continue
            value = entry.get("vram_gb")
            if isinstance(value, bool) or value is None:
                continue
            try:
                if float(value) > 0:
                    vrams.add(int(value))
            except (TypeError, ValueError):
                continue
    return vrams


def _plan_targets(current_cache, modern_parts, categories=("cpu", "gpu")):
    """Build one lookup target per eligible CPU model / GPU variant."""
    targets = []

    cpus = {}
    for row in (current_cache.get("cpus") or []) if "cpu" in categories else []:
        if not isinstance(row, dict) or not ranking.is_eligible("cpu", row):
            continue
        key = ranking.cpu_model_key(row.get("name"))
        if not key:
            continue
        previous = cpus.get(key)
        if previous is None or (row.get("mark") or 0) > (previous.get("mark") or 0):
            cpus[key] = row
    for key, row in sorted(cpus.items()):
        query = newegg_quote.query_for_part("cpu", row)
        if not query:
            continue
        targets.append({
            "category": "cpu",
            "key": key,
            "vram_gb": None,
            "query": query,
            "current_price": row.get("price"),
            "row_name": row.get("name"),
        })

    gpus = {}
    for row in (current_cache.get("gpus") or []) if "gpu" in categories else []:
        if not isinstance(row, dict) or not ranking.is_eligible("gpu", row):
            continue
        key = ranking.gpu_model_key(row.get("name"))
        if not key:
            continue
        capacity = _capacity_from_name(row.get("name"))
        if capacity is None:
            raw_vram = row.get("vram_gb")
            if isinstance(raw_vram, (int, float)) and not isinstance(raw_vram, bool) and raw_vram > 0:
                capacity = int(raw_vram)
        if capacity is None:
            existing = _existing_gpu_vrams(modern_parts, key)
            if len(existing) == 1:
                capacity = next(iter(existing))
        if capacity is None and len(_existing_gpu_vrams(modern_parts, key)) > 1:
            # Adding one price for an ambiguous key would be wrong for the other
            # VRAM variant; explicit rows such as "RTX 5060 Ti 16GB" still update.
            continue
        variant = (key, capacity)
        if variant in gpus:
            continue
        name = str(row.get("name") or "").strip()
        query = newegg_quote.query_for_part("gpu", row)
        if not query:
            continue
        if capacity is not None and not re.search(r"\b\d+\s*GB\b", query, re.I):
            query = f"{query} {capacity}GB"
        gpus[variant] = {
            "category": "gpu",
            "key": key,
            "vram_gb": capacity,
            "query": query,
            "current_price": row.get("price"),
            "row_name": name,
        }
    targets.extend(gpus[key] for key in sorted(gpus, key=lambda item: (item[0], item[1] if item[1] is not None else -1)))
    return targets


def _lookup(target, search=None):
    search = search or newegg_quote._product_search
    last_error = None
    for attempt in range(LOOKUP_ATTEMPTS):
        try:
            products = search(target["query"])
            product = newegg_quote._pick_product(
                target["category"], target["query"], products
            )
            if not product:
                return {"status": "no_match", "target": target}
            price = newegg_quote._price(product)
            item_number = newegg_quote._clean_name(product.get("ItemNumber"))
            description = newegg_quote._clean_name(
                product.get("WebDescription") or product.get("ViewDescription")
            )
            if price is None or price <= 0 or not item_number or not description:
                return {"status": "no_match", "target": target}
            return {
                "status": "matched",
                "target": target,
                "price": price,
                "item_number": item_number,
                "description": description[:240],
                "url": newegg_quote._item_url(item_number),
            }
        except Exception as exc:
            last_error = exc
            if attempt + 1 < LOOKUP_ATTEMPTS:
                time.sleep(0.8 * (attempt + 1))
    return {
        "status": "error",
        "target": target,
        "error": f"{type(last_error).__name__}: {last_error}"[:200],
    }


def _validate_update(result):
    if result.get("status") != "matched":
        return result.get("error") or "no exact Newegg match"
    target = result["target"]
    price = result.get("price")
    if not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
        return "invalid price"
    category = target["category"]
    maximum = newegg_quote.MAX_PRICE.get(category, 100000)
    if price > maximum:
        return f"price above sanity cap ({price} > {maximum})"
    current = target.get("current_price")
    if isinstance(current, (int, float)) and not isinstance(current, bool) and current > 0:
        ratio = price / current
        if ratio > MAX_RATIO_INCREASE:
            return f"price jump too large ({current} -> {price}, {ratio:.2f}x)"
        if ratio < MIN_RATIO_DECREASE:
            return f"price drop too large ({current} -> {price}, {ratio:.2f}x)"
    return None


def _apply_updates(modern_parts, updates, updated_at=None):
    """Replace stale overrides for updated keys and return a new dataset dict."""
    result = copy.deepcopy(modern_parts)
    stamp = updated_at or datetime.now(timezone.utc).isoformat()
    for list_key in ("cpu_prices", "gpu_prices", "pcpp_cpu_prices", "pcpp_gpu_prices"):
        if not isinstance(result.get(list_key), list):
            result[list_key] = []

    cpu_updates = [item for item in updates if item["category"] == "cpu"]
    gpu_updates = [item for item in updates if item["category"] == "gpu"]

    if cpu_updates:
        keys = {item["key"] for item in cpu_updates}
        result["pcpp_cpu_prices"] = [
            entry for entry in result["pcpp_cpu_prices"]
            if not (isinstance(entry, dict) and entry.get("key") in keys)
        ]
        result["cpu_prices"] = [
            entry for entry in result["cpu_prices"]
            if not (isinstance(entry, dict) and entry.get("key") in keys)
        ]
        for item in sorted(cpu_updates, key=lambda value: value["key"]):
            result["cpu_prices"].append({
                "key": item["key"],
                "name": item["description"],
                "price": item["price"],
                "link": item["url"],
                "source": "Newegg",
                "updated": stamp,
            })

    if gpu_updates:
        gpu_keys = {(item["key"], item["vram_gb"]) for item in gpu_updates}
        gpu_model_keys = {item["key"] for item in gpu_updates}

        def keep_gpu(entry):
            if not isinstance(entry, dict):
                return True
            key = entry.get("key")
            if key not in gpu_model_keys:
                return True
            raw = entry.get("vram_gb")
            vram = int(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None
            if vram is None:
                # Drop legacy/ambiguous key-only overrides when a concrete
                # variant price is being refreshed; otherwise the old entry
                # would still win for rows whose name omits the VRAM size.
                return False
            return (key, vram) not in gpu_keys

        result["pcpp_gpu_prices"] = [
            entry for entry in result["pcpp_gpu_prices"] if keep_gpu(entry)
        ]
        result["gpu_prices"] = [
            entry for entry in result["gpu_prices"] if keep_gpu(entry)
        ]
        for item in sorted(
            gpu_updates,
            key=lambda value: (value["key"], value["vram_gb"] if value["vram_gb"] is not None else -1),
        ):
            result["gpu_prices"].append({
                "key": item["key"],
                "vram_gb": item["vram_gb"],
                "name": item["description"],
                "price": item["price"],
                "link": item["url"],
                "source": "Newegg",
                "updated": stamp,
            })
    return result


def _write_dataset(path, payload):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _tokens(text):
    value = str(text or "").lower()
    value = re.sub(r"\bwi[\s-]*fi\s*([0-9][a-z]?)", r"wifi\1", value)
    value = re.sub(r"\b(\d+(?:\.\d+)?)\s*(gb|tb)\b", r"\1\2", value)
    value = re.sub(r"\b(\d+)\s*w\b", r"\1w", value)
    return re.findall(r"[a-z0-9]+", value)


def _contains_token_run(needles, haystack):
    if not needles:
        return False
    span = len(needles)
    if span > len(haystack):
        return False
    first = needles[0]
    for index in range(len(haystack) - span + 1):
        if haystack[index] == first and haystack[index:index + span] == needles:
            return True
    return False


def _compact(text):
    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())


def _form_factor_class(text):
    low = re.sub(r"[^a-z0-9]+", " ", str(text or "").lower())
    low = f" {low} "
    if " e atx " in low or " eatx " in low:
        return "eatx"
    if any(item in low for item in (" micro atx ", " microatx ", " matx ", " m atx ")):
        return "matx"
    if any(item in low for item in (" mini itx ", " miniitx ", " itx ")):
        return "itx"
    if " atx " in low:
        return "atx"
    return None


def _catalog_row_requirements(row, category):
    if not isinstance(row, dict):
        return None
    brand = str(row.get("brand") or "").strip()
    brand_tokens = set(_tokens(brand)) - {"inc", "co", "corporation", "ltd", "the"}
    if not brand_tokens:
        return None
    # Reject malformed rows whose "brand" is only a wattage value (e.g.
    # "850W,"); otherwise any same-wattage product can match on generic tokens.
    if not any(
        re.search(r"[a-z]", tok) and not re.fullmatch(r"\d+(?:\.\d+)?w", tok)
        for tok in brand_tokens
    ):
        return None
    model_field = str(row.get("model") or "").strip()
    if model_field:
        model_text = model_field
    else:
        name = str(row.get("name") or "").strip()
        if brand and name.lower().startswith(brand.lower()):
            model_text = name[len(brand):].lstrip(" ,;:-|")
        else:
            model_text = name
        model_text = re.split(r"[,;(]", model_text)[0]
    model_tokens = _tokens(model_text)
    if not model_tokens:
        return None
    if set(model_tokens) <= GENERIC_MODEL_TOKENS:
        return None
    full_text = f"{row.get('name') or ''} {row.get('model') or ''}"
    req = {
        "category": category,
        "brand_tokens": brand_tokens,
        "model_tokens": model_tokens,
        "row_tokens": set(_tokens(full_text)),
        "row": row,
    }
    if category == "memory":
        try:
            capacity = float(row.get("capacity_gb") or 0)
        except (TypeError, ValueError):
            capacity = 0
        req["capacity"] = capacity if capacity > 0 else None
        req["ddr"] = str(row.get("module_type") or "").lower().replace(" ", "")
        if not req["ddr"]:
            ddr_match = re.search(r"\bddr([45])\b", full_text, re.I)
            req["ddr"] = f"ddr{ddr_match.group(1)}" if ddr_match else ""
        try:
            speed = float(row.get("speed_ghz") or 0)
        except (TypeError, ValueError):
            speed = 0
        req["speed_mhz"] = (
            round(speed if speed >= 100 else speed * 1000) if speed > 0 else None
        )
        if req["speed_mhz"] is None:
            req["speed_mhz"] = _parse_memory_speed_mhz(full_text)
        try:
            cas = float(row.get("cas_timing") or 0)
        except (TypeError, ValueError):
            cas = 0
        req["cas"] = int(round(cas)) if cas > 0 else None
        if req["cas"] is None:
            req["cas"] = _parse_cas_timing(full_text)
        modules = row.get("modules")
        try:
            module_size = float(row.get("module_size_gb") or 0)
        except (TypeError, ValueError):
            module_size = 0.0
        parsed_modules = _parse_memory_modules(full_text)
        if not modules and parsed_modules:
            modules = parsed_modules[0]
        if module_size <= 0 and parsed_modules:
            module_size = parsed_modules[1]
        req["modules"] = modules
        req["module_size_gb"] = module_size if module_size > 0 else None
    elif category == "storage":
        try:
            capacity = float(row.get("capacity_gb") or 0)
        except (TypeError, ValueError):
            capacity = 0
        req["capacity"] = capacity if capacity > 0 else None
        iface = str(row.get("interface") or "").lower()
        if "sas" in iface:
            req["interface"] = "SAS"
        elif "sata" in iface:
            req["interface"] = "SATA"
        elif "m.2" in iface or "nvme" in iface or "pcie" in iface or "pci-e" in iface:
            req["interface"] = "PCIE"
        else:
            req["interface"] = None
        req["form_factor"] = (
            newegg_quote._storage_form_factor(row.get("form_factor") or "")
            or newegg_quote._storage_form_factor(row.get("name") or "")
        )
    elif category == "psu":
        try:
            wattage = int(row.get("wattage") or 0)
        except (TypeError, ValueError):
            wattage = 0
        req["wattage"] = wattage if wattage > 0 else None
        efficiency = str(row.get("efficiency") or "").lower()
        match = re.search(r"bronze|silver|gold|platinum|titanium", efficiency)
        req["efficiency"] = match.group(0) if match else None
    elif category == "motherboard":
        req["socket"] = _compact(row.get("socket")) or None
    elif category == "case":
        req["form_factor"] = _form_factor_class(
            row.get("form_factor") or row.get("name") or ""
        )
    return req


def _catalog_product_info(product):
    if not isinstance(product, dict) or product.get("IsRefurbished"):
        return None
    description = newegg_quote._clean_name(
        product.get("WebDescription") or product.get("ViewDescription")
    )
    price = newegg_quote._price(product)
    if not description or price is None or price <= 0:
        return None
    low = description.lower()
    if re.search(r"\brefurbished\b|\brenewed\b|\bused\b", low):
        return None
    item_number = newegg_quote._clean_name(product.get("ItemNumber"))
    if not item_number:
        return None
    speed_match = re.search(r"\bddr[2-5][\s\-/]*(\d{3,5})\b", low)
    if not speed_match:
        speed_match = re.search(r"\b(\d{3,5})\s*(?:mhz|mt/s)\b", low)
    speed_mhz = None
    if speed_match:
        try:
            speed_mhz = int(speed_match.group(1))
        except ValueError:
            speed_mhz = None
    else:
        pc_match = re.search(r"\bpc[2-5][\s\-/]*(\d{4,5})\b", low)
        if pc_match:
            try:
                speed_mhz = int(pc_match.group(1)) // 8
            except ValueError:
                speed_mhz = None
    cl = _parse_cas_timing(low)
    token_list = _tokens(description)
    return {
        "desc": description,
        "price": price,
        "item": item_number,
        "url": newegg_quote._item_url(item_number),
        "tokens": set(token_list),
        "token_list": token_list,
        "compact": _compact(description),
        "low": low,
        "speed_mhz": speed_mhz,
        "cl": cl,
        "modules": newegg_quote._modules(description),
    }


def _catalog_matches(req, product_info):
    if not req["brand_tokens"] <= product_info["tokens"]:
        return False
    if not _contains_token_run(req["model_tokens"], product_info["token_list"]):
        return False
    if _has_unrequested_variant(req, product_info):
        return False
    category = req["category"]
    desc = product_info["desc"]
    low = product_info["low"]
    if category == "memory":
        if re.search(r"\bsodimm\b|\bso-dimm\b|\blaptop\b|\bnotebook\b", low):
            return False
        if req["capacity"] is not None:
            cap = newegg_quote._capacity_gb(desc)
            if cap is None or abs(cap - req["capacity"]) > 0.01:
                return False
        if req["ddr"] and req["ddr"] not in product_info["compact"]:
            return False
        if req["speed_mhz"] is not None:
            if product_info["speed_mhz"] != req["speed_mhz"]:
                return False
        if req["cas"] is not None:
            if product_info["cl"] != req["cas"]:
                return False
        if req["modules"]:
            modules = product_info.get("modules")
            if modules is None:
                # Single-module kits are routinely listed without "(1 x NGB)";
                # multi-module kits must prove their module layout.
                if int(req["modules"]) != 1:
                    return False
            else:
                if int(modules[0]) != int(req["modules"]):
                    return False
                if req.get("module_size_gb") is not None:
                    if abs(float(modules[1]) - float(req["module_size_gb"])) > 0.01:
                        return False
    elif category == "storage":
        if req["capacity"] is not None:
            cap = newegg_quote._capacity_gb(desc)
            if cap is None or abs(cap - req["capacity"]) > 0.01:
                return False
        if req["interface"] and newegg_quote._storage_interface(desc) != req["interface"]:
            return False
        if req["form_factor"]:
            if newegg_quote._storage_form_factor(desc) != req["form_factor"]:
                return False
        if (not re.search(r"\b(?:ssd|nvme|solid\s+state)\b", low)
                and "m.2" not in low and "m2" not in low):
            return False
        if (re.search(r"\bhard\s+drive\b|\bhdd\b", low)
                and not re.search(r"\b(?:ssd|nvme|solid\s+state)\b", low)):
            return False
    elif category == "psu":
        if req["wattage"] is not None:
            wattage = newegg_quote._wattage(desc)
            if wattage is None or int(wattage) != int(req["wattage"]):
                return False
        if req["efficiency"] and req["efficiency"] not in product_info["tokens"]:
            return False
    elif category == "motherboard":
        if req["socket"] and req["socket"] not in product_info["compact"]:
            return False
    elif category == "case":
        if req["form_factor"] and _form_factor_class(desc) != req["form_factor"]:
            return False
    return True


def _catalog_sanity_reason(old_price, new_price):
    if not isinstance(new_price, (int, float)) or not math.isfinite(new_price) or new_price <= 0:
        return "invalid price"
    if isinstance(old_price, (int, float)) and not isinstance(old_price, bool) and old_price > 0:
        ratio = new_price / old_price
        if ratio > MAX_RATIO_INCREASE:
            return f"price jump too large ({old_price} -> {new_price}, {ratio:.2f}x)"
        if ratio < MIN_RATIO_DECREASE:
            return f"price drop too large ({old_price} -> {new_price}, {ratio:.2f}x)"
    return None


def _catalog_search_page(query, page):
    last_error = None
    for attempt in range(LOOKUP_ATTEMPTS):
        try:
            result = newegg_quote._rpc(
                newegg_quote.PRODUCT_SEARCH_ENDPOINT,
                newegg_quote.PRODUCT_SEARCH_TOOL,
                {"query": query, "page": page},
                newegg_quote.PRODUCT_HEADERS,
            )
            products = result.get("products") if isinstance(result, dict) else None
            return products if isinstance(products, list) else []
        except Exception as exc:
            last_error = exc
            if attempt + 1 < LOOKUP_ATTEMPTS:
                time.sleep(0.8 * (attempt + 1))
    raise last_error or RuntimeError("Newegg search failed")


def _fetch_catalog_pool(category, queries, *, pages=DEFAULT_POOL_PAGES,
                        workers=DEFAULT_WORKERS, page_search=None):
    page_search = page_search or _catalog_search_page
    pool = {}
    errors = []
    jobs = [(query, page) for query in queries for page in range(1, max(1, int(pages)) + 1)]
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as executor:
        futures = {
            executor.submit(page_search, query, page): (query, page)
            for query, page in jobs
        }
        for future in as_completed(futures):
            query, page = futures[future]
            try:
                products = future.result() or []
            except Exception as exc:
                if len(errors) < 10:
                    errors.append(f"{query} p{page}: {type(exc).__name__}: {exc}"[:180])
                continue
            for product in products:
                info = _catalog_product_info(product)
                if not info:
                    continue
                existing = pool.get(info["item"])
                if existing is None or info["price"] < existing["price"]:
                    pool[info["item"]] = info
    return list(pool.values()), errors


def _apply_catalog_row_update(row, category, update, stamp):
    price = float(update["price"])
    row["price"] = price
    if category in ("memory", "storage"):
        try:
            capacity = float(row.get("capacity_gb") or 0)
        except (TypeError, ValueError):
            capacity = 0
        if capacity > 0:
            row["price_per_gb"] = round(price / capacity, 4)
            row["value"] = round(capacity / price, 4)
    elif category == "psu":
        try:
            wattage = float(row.get("wattage") or 0)
        except (TypeError, ValueError):
            wattage = 0
        if wattage > 0:
            row["price_per_watt"] = round(price / wattage, 4)
            row["value"] = round(wattage / price, 4)
    else:
        row["value"] = round(1.0 / price, 4)
    row["link"] = update["url"]
    row["price_source"] = "Newegg"
    row["price_link"] = update["url"]
    row["price_updated"] = stamp


def refresh_catalog_categories(modern_parts, *, categories=CATALOG_CATEGORIES,
                               workers=DEFAULT_WORKERS, pages=DEFAULT_POOL_PAGES,
                               page_search=None, dry_run=True):
    updated_parts = copy.deepcopy(modern_parts)
    stamp = datetime.now(timezone.utc).isoformat()
    summary_categories = {}
    updates = []
    skipped_prices = []
    for category in categories:
        if category not in CATALOG_CATEGORIES:
            continue
        queries = CATALOG_QUERIES.get(category) or []
        products, errors = _fetch_catalog_pool(
            category, queries, pages=pages, workers=workers, page_search=page_search,
        )
        rows = updated_parts.get(category)
        if not isinstance(rows, list):
            rows = []
            updated_parts[category] = rows
        eligible = matched = changed = 0
        skipped_no_model = skipped_no_match = skipped_price = 0
        for row in rows:
            if not isinstance(row, dict) or not row.get("price"):
                continue
            if not ranking.is_eligible(category, row):
                continue
            eligible += 1
            req = _catalog_row_requirements(row, category)
            if not req:
                skipped_no_model += 1
                continue
            matches = [product for product in products if _catalog_matches(req, product)]
            if not matches:
                skipped_no_match += 1
                continue
            matches.sort(key=lambda product: product["price"])
            best = matches[0]
            reason = _catalog_sanity_reason(row.get("price"), best["price"])
            if reason:
                skipped_price += 1
                if len(skipped_prices) < 100:
                    skipped_prices.append({
                        "category": category,
                        "name": row.get("name"),
                        "old_price": row.get("price"),
                        "new_price": best["price"],
                        "item_number": best["item"],
                        "reason": reason,
                    })
                continue
            old_price = row.get("price")
            matched += 1
            if abs(float(best["price"]) - float(old_price or 0)) > 0.005:
                changed += 1
            update = {
                "category": category,
                "name": row.get("name"),
                "previous_price": old_price,
                "price": best["price"],
                "description": best["desc"],
                "item_number": best["item"],
                "url": best["url"],
                "match_count": len(matches),
            }
            _apply_catalog_row_update(row, category, update, stamp)
            updates.append(update)
        summary_categories[category] = {
            "eligible": eligible,
            "pool": len(products),
            "matched": matched,
            "changed": changed,
            "skipped_no_model": skipped_no_model,
            "skipped_no_match": skipped_no_match,
            "skipped_price": skipped_price,
            "errors": errors,
        }
    return {
        "generated_at": stamp,
        "dry_run": bool(dry_run),
        "categories": summary_categories,
        "updates": updates,
        "skipped_price": skipped_prices,
    }, updated_parts


def _cpu_requirements(row):
    if not isinstance(row, dict):
        return None
    name = str(row.get("name") or "").strip()
    brand = str(row.get("brand") or "").strip()
    brand_tokens = set(_tokens(brand))
    if not brand_tokens:
        first = name.split()[0] if name.split() else ""
        brand_tokens = set(_tokens(first))
    if not brand_tokens:
        return None
    clean = re.split(r"\s*@\s*", name)[0]
    clean = re.split(r"[,;(]", clean)[0].strip()
    if brand and clean.lower().startswith(brand.lower()):
        model_text = clean[len(brand):].lstrip(" -:")
    else:
        pieces = clean.split()
        brand_words = {word.lower() for word in brand.split()}
        if pieces and pieces[0].lower() in brand_words:
            model_text = " ".join(pieces[1:])
        else:
            model_text = clean
    model_tokens = _tokens(model_text)
    if not model_tokens:
        return None
    return {
        "category": "cpu",
        "brand_tokens": brand_tokens,
        "model_tokens": model_tokens,
        "key": ranking.cpu_model_key(name),
        "row": row,
    }


def _cpu_product_key(description):
    """Extract a canonical CPU key from a Newegg listing title."""
    return ranking.cpu_model_key(description)


def _cpu_matches(req, product_info):
    if not req["brand_tokens"] <= product_info["tokens"]:
        return False
    low = product_info["low"]
    if CPU_JUNK_RE.search(low):
        return False
    if not CPU_TERMS_RE.search(low):
        return False
    product_key = _cpu_product_key(product_info["desc"])
    if req.get("key") and product_key is not None:
        return product_key == req["key"]
    if not _contains_token_run(req["model_tokens"], product_info["token_list"]):
        return False
    return True


def _parse_stamp(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def _stale_override(entry, now, max_age_hours=STALE_OVERRIDE_HOURS):
    stamp = _parse_stamp(entry.get("updated"))
    if stamp is None:
        return True
    return (now - stamp) > timedelta(hours=max_age_hours)


def refresh_cpu_pool(current_cache, modern_parts, *, workers=DEFAULT_WORKERS,
                     pages=DEFAULT_POOL_PAGES, page_search=None, dry_run=True):
    """Refresh CPU override prices from a bounded Newegg CPU listing pool.

    Matched models get a fresh Newegg override. Older overrides without a
    current Newegg match are pruned so the freshly scraped PassMark price is
    shown instead of a stale retail quote.
    """
    target_rows = {}
    for row in current_cache.get("cpus") or []:
        if not isinstance(row, dict):
            continue
        key = ranking.cpu_model_key(row.get("name"))
        if not key:
            continue
        if not (ranking.is_eligible("cpu", row) or row.get("price_source")):
            continue
        req = _cpu_requirements(row)
        if not req:
            continue
        previous = target_rows.get(key)
        if previous is not None:
            old_name = str(previous["row"].get("name") or "")
            new_name = str(row.get("name") or "")
            if "@" in new_name and "@" not in old_name:
                continue
            if previous["row"].get("price_source") and not row.get("price_source"):
                continue
        target_rows[key] = req

    products, errors = _fetch_catalog_pool(
        "cpu", CPU_QUERIES, pages=pages, workers=workers, page_search=page_search,
    )
    updates = []
    skipped_price = 0
    sanity_skipped_keys = set()
    for key in sorted(target_rows):
        req = target_rows[key]
        matches = [product for product in products if _cpu_matches(req, product)]
        if not matches:
            continue
        matches.sort(key=lambda product: product["price"])
        best = matches[0]
        old_price = req["row"].get("price")
        reason = _catalog_sanity_reason(old_price, best["price"])
        if reason:
            skipped_price += 1
            sanity_skipped_keys.add(key)
            continue
        updates.append({
            "category": "cpu",
            "key": key,
            "vram_gb": None,
            "query": req["row"].get("name") or "",
            "previous_price": old_price,
            "price": best["price"],
            "description": best["desc"],
            "item_number": best["item"],
            "url": best["url"],
            "status": "matched",
        })
    now = datetime.now(timezone.utc)
    stamp = now.isoformat()
    matched_keys = {item["key"] for item in updates}
    pruned = []
    base_parts = copy.deepcopy(modern_parts)
    # Only prune from a complete, error-free pool: a partial Newegg outage must
    # not delete valid overrides for models whose query failed. Keep matches
    # that were rejected by the sanity check, and only prune targeted keys.
    prunable_keys = set(target_rows) - matched_keys - sanity_skipped_keys
    if products and not errors:
        for list_key in CPU_OVERRIDE_LISTS:
            kept = []
            for entry in base_parts.get(list_key) or []:
                if not isinstance(entry, dict):
                    kept.append(entry)
                    continue
                key = entry.get("key")
                if key in prunable_keys and _stale_override(entry, now):
                    pruned.append({
                        "list": list_key,
                        "key": key,
                        "price": entry.get("price"),
                        "updated": entry.get("updated"),
                    })
                    continue
                kept.append(entry)
            base_parts[list_key] = kept
    new_parts = _apply_updates(base_parts, updates, stamp) if updates else base_parts
    summary = {
        "generated_at": stamp,
        "dry_run": bool(dry_run),
        "targets": len(target_rows),
        "pool": len(products),
        "matched": len(updates),
        "changed": sum(
            1 for item in updates
            if abs(float(item["price"]) - float(item["previous_price"] or 0)) > 0.005
        ),
        "pruned": len(pruned),
        "pruned_overrides": pruned,
        "skipped_price": skipped_price,
        "errors": errors,
        "updates": updates,
    }
    return summary, new_parts


def refresh(current_cache, modern_parts, *, workers=DEFAULT_WORKERS, search=None,
            dry_run=True, report_path=None, categories=("cpu", "gpu")):
    targets = _plan_targets(current_cache, modern_parts, categories=categories)
    results = []
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        futures = {pool.submit(_lookup, target, search): target for target in targets}
        for future in as_completed(futures):
            results.append(future.result())

    updates = []
    skipped = []
    for result in sorted(
        results,
        key=lambda item: (
            item["target"]["category"],
            item["target"]["key"],
            item["target"].get("vram_gb") if item["target"].get("vram_gb") is not None else -1,
        ),
    ):
        reason = _validate_update(result)
        target = result["target"]
        if reason:
            skipped.append({
                "category": target["category"],
                "key": target["key"],
                "vram_gb": target.get("vram_gb"),
                "query": target["query"],
                "reason": reason,
            })
            continue
        updates.append({
            "category": target["category"],
            "key": target["key"],
            "vram_gb": target.get("vram_gb"),
            "query": target["query"],
            "previous_price": target.get("current_price"),
            "price": result["price"],
            "description": result["description"],
            "item_number": result["item_number"],
            "url": result["url"],
            "status": result["status"],
        })

    now = datetime.now(timezone.utc)
    stamp = now.isoformat()
    base_parts = copy.deepcopy(modern_parts)
    pruned = []
    if "gpu" in categories:
        gpu_errors = any(
            result.get("status") == "error"
            for result in results
            if result.get("target", {}).get("category") == "gpu"
        )
        if not gpu_errors:
            matched_gpu = {
                (item["key"], item.get("vram_gb"))
                for item in updates if item["category"] == "gpu"
            }
            for list_key in ("gpu_prices", "pcpp_gpu_prices"):
                kept = []
                for entry in base_parts.get(list_key) or []:
                    if not isinstance(entry, dict):
                        kept.append(entry)
                        continue
                    key = entry.get("key")
                    variant = (key, entry.get("vram_gb"))
                    if (key and variant not in matched_gpu
                            and _stale_override(entry, now)):
                        pruned.append({
                            "list": list_key,
                            "key": key,
                            "vram_gb": entry.get("vram_gb"),
                            "price": entry.get("price"),
                            "updated": entry.get("updated"),
                        })
                        continue
                    kept.append(entry)
                base_parts[list_key] = kept
    new_parts = _apply_updates(base_parts, updates, stamp) if updates else base_parts
    summary = {
        "generated_at": stamp,
        "dry_run": bool(dry_run),
        "targets": len(targets),
        "matched": len(updates),
        "skipped": len(skipped),
        "pruned": len(pruned),
        "pruned_overrides": pruned,
        "updates": updates,
        "skipped_details": skipped,
    }
    if report_path:
        with open(report_path, "w", encoding="utf-8") as handle:
            json.dump(summary, handle, ensure_ascii=False, indent=2)
    if not dry_run and updates:
        _write_dataset(DATASET_PATH, new_parts)
    return summary, new_parts


def main(argv=None):
    global DATASET_PATH
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write datasets/modern_parts.json")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument(
        "--categories",
        default=",".join(ALL_CATEGORIES),
        help="comma-separated categories (default: all)",
    )
    parser.add_argument("--pages", type=int, default=DEFAULT_POOL_PAGES,
                        help="search pages per broad query for non-CPU/GPU categories")
    parser.add_argument("--report", help="optional path for a JSON update/skip report")
    parser.add_argument("--dataset", default=DATASET_PATH, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    selected = [item.strip().lower() for item in args.categories.split(",") if item.strip()]
    unknown = [item for item in selected if item not in ALL_CATEGORIES]
    if unknown or not selected:
        print("Unknown categories:", ", ".join(unknown or ["<none>"]), file=sys.stderr)
        return 2
    with open(args.dataset, encoding="utf-8") as handle:
        modern_parts = json.load(handle)

    # Allow tests/scripts to redirect the dataset path while keeping refresh()
    # pure with respect to file writes until the final step.
    DATASET_PATH = args.dataset
    updated_parts = copy.deepcopy(modern_parts)
    override_summary = None
    cpu_summary = None
    catalog_summary = None
    if any(category in OVERRIDE_CATEGORIES for category in selected):
        current_cache = cache.load_cache("us")
        if not isinstance(current_cache, dict):
            print("No US cache found; run scripts/refresh_data.py first.", file=sys.stderr)
            return 2
        if "gpu" in selected:
            override_summary, updated_parts = refresh(
                current_cache,
                updated_parts,
                workers=args.workers,
                dry_run=True,
                categories=("gpu",),
            )
        if "cpu" in selected:
            cpu_summary, updated_parts = refresh_cpu_pool(
                current_cache,
                updated_parts,
                workers=args.workers,
                pages=args.pages,
                dry_run=True,
            )
    row_categories = [category for category in selected if category in CATALOG_CATEGORIES]
    if row_categories:
        catalog_summary, updated_parts = refresh_catalog_categories(
            updated_parts,
            categories=row_categories,
            workers=args.workers,
            pages=args.pages,
            dry_run=True,
        )

    changed = bool(
        (override_summary and override_summary["updates"])
        or (cpu_summary and (cpu_summary["updates"] or cpu_summary.get("pruned")))
        or (catalog_summary and catalog_summary["updates"])
    )
    if args.report:
        report = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "dry_run": not args.apply,
            "overrides": override_summary,
            "cpu_pool": cpu_summary,
            "catalog": catalog_summary,
        }
        with open(args.report, "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
    if args.apply and changed:
        _write_dataset(args.dataset, updated_parts)

    mode = "apply" if args.apply else "dry-run"
    if override_summary:
        print(
            f"gpu targets={override_summary['targets']} matched={override_summary['matched']} "
            f"skipped={override_summary['skipped']} mode={mode}"
        )
        for item in override_summary["updates"]:
            print(
                f"  {item['category'].upper()} {item['key']}"
                + (f" {item['vram_gb']}GB" if item["vram_gb"] is not None else "")
                + f": {item['previous_price']} -> {item['price']} ({item['item_number']})"
            )
        for item in override_summary["skipped_details"]:
            print(
                f"  SKIP {item['category'].upper()} {item['key']}"
                + (f" {item['vram_gb']}GB" if item["vram_gb"] is not None else "")
                + f": {item['reason']}"
            )
    if cpu_summary:
        print(
            f"cpu targets={cpu_summary['targets']} pool={cpu_summary['pool']} "
            f"matched={cpu_summary['matched']} changed={cpu_summary['changed']} "
            f"pruned={cpu_summary.get('pruned', 0)} "
            f"skipped_price={cpu_summary['skipped_price']} "
            f"errors={len(cpu_summary['errors'])} mode={mode}"
        )
        for item in cpu_summary["updates"][:40]:
            print(
                f"  CPU {item['key']}: {item['previous_price']} -> "
                f"{item['price']} ({item['item_number']})"
            )
        if len(cpu_summary["updates"]) > 40:
            print(f"  ... and {len(cpu_summary['updates']) - 40} more (see --report)")
        if cpu_summary.get("pruned"):
            print(
                "  pruned stale CPU overrides (falling back to fresh PassMark prices): "
                + ", ".join(
                    sorted({entry["key"] for entry in cpu_summary["pruned_overrides"]})[:20]
                )
                + (" ..." if cpu_summary["pruned"] > 20 else "")
            )
    if catalog_summary:
        for category, stats in catalog_summary["categories"].items():
            print(
                f"{category}: eligible={stats['eligible']} pool={stats['pool']} "
                f"matched={stats['matched']} changed={stats['changed']} "
                f"skipped_no_model={stats['skipped_no_model']} "
                f"skipped_no_match={stats['skipped_no_match']} "
                f"skipped_price={stats['skipped_price']} errors={len(stats['errors'])}"
            )
            for error in stats["errors"][:3]:
                print(f"  ! {error}")
        sample_updates = catalog_summary["updates"]
        shown = sample_updates[:20]
        for item in shown:
            print(
                f"  {item['category'].upper()} {item['name'][:55]}: "
                f"{item['previous_price']} -> {item['price']} ({item['item_number']})"
            )
        if len(sample_updates) > len(shown):
            print(f"  ... and {len(sample_updates) - len(shown)} more (see --report)")
    if args.apply and changed:
        print("updated", DATASET_PATH)
        print("next: run python scripts/refresh_data.py --publish")
    return 0


if __name__ == "__main__":
    sys.exit(main())
