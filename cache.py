import copy, gzip, json, math, os, re, time, threading, logging
logger = logging.getLogger("pcparts.cache")
from datetime import datetime, timedelta, timezone
from ranking import cpu_model_key, gpu_model_key, looks_like_hdd_name

REGION_CURRENCY = {"us":"USD","uk":"GBP","ca":"CAD","au":"AUD","de":"EUR","fr":"EUR","es":"EUR","it":"EUR","in":"INR","nz":"NZD","ie":"EUR","be":"EUR","se":"SEK"}
# Regions with a scheduled scrape and committed snapshot. Other REGION_CURRENCY
# codes are still valid formatting/retailer regions, but never trigger
# on-demand scrapes or affect /health.
SUPPORTED_REGIONS = ("us", "uk", "ca", "au", "de")
CURRENCY_SYMBOL = {"USD":"$","GBP":chr(163),"CAD":"C$","AUD":"A$","EUR":chr(8364),"INR":chr(8377),"NZD":"NZ$","SEK":"kr"}
ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
CACHE_TTL = 10 * 60  # 10 minutes
DATA_KEYS = ("cpus","gpus","memory","storage","psu","motherboard","case","cooler","prebuilts","monitor","keyboard","mouse","headphones","network","ups","sound","webcam","speakers","external_storage","router","thermal_paste","surge_protector")

_scrape_lock = threading.Lock()
_scrape_threads = {}
_fx_state = {"at": 0.0, "rates": None}
_history_mem = {}
_history_lock = threading.Lock()


def _valid_region(region):
    return region if region in REGION_CURRENCY else "us"

def _cache_path(region="us"):
    return os.path.join(os.path.dirname(__file__), "data", f"cache_{_valid_region(region)}.json")

def _history_path(region="us"):
    return os.path.join(os.path.dirname(__file__), "data", f"price_history_{_valid_region(region)}.json")

def _ecb_rates():
    import urllib.request
    from defusedxml import ElementTree as ET
    if _fx_state["rates"] and time.time() - _fx_state["at"] < 12 * 3600:
        return _fx_state["rates"]
    with urllib.request.urlopen(ECB_URL, timeout=15) as r:
        root = ET.fromstring(r.read())
    rates = {"EUR": 1.0}
    for el in root.iter():
        cur, rate = el.attrib.get("currency"), el.attrib.get("rate")
        if cur and rate:
            rates[cur] = float(rate)
    _fx_state["rates"], _fx_state["at"] = rates, time.time()
    return rates

def _fx_rate(region):
    """Multiplier from USD to the region's currency, or None when no rate is available."""
    cur = REGION_CURRENCY.get(_valid_region(region), "USD")
    if cur == "USD":
        return 1.0
    try:
        rates = _ecb_rates()
        return rates[cur] / rates["USD"]
    except Exception:
        return None

def _ensure_dir():
    os.makedirs(os.path.dirname(_cache_path()), exist_ok=True)


PART_DEDUPE_KEYS = (
    "name", "capacity_gb", "speed_ghz", "wattage", "form_factor", "price",
    "source", "module_type", "storage_type", "interface", "color",
    "modules", "module_size_gb", "psu_wattage", "side_panel", "refresh_rate",
    "resolution", "panel_type", "connection", "style", "switches",
    "tracking", "max_dpi", "capacity_va", "capacity_w",
)


NUMERIC_ROW_FIELDS = (
    "price", "value", "mark", "rank", "score", "cores", "threads", "tdp",
    "vram_gb", "length", "capacity_gb", "price_per_gb", "module_size_gb",
    "speed_ghz", "modules", "cas_timing", "wattage", "price_per_watt",
    "max_ram_gb", "ram_slots", "psu_wattage", "radiator_size", "size",
    "refresh_rate", "response_time", "max_dpi", "capacity_va", "capacity_w",
    "joule_rating", "outlets", "decibels", "prev_price", "price_change_pct",
    "discount_pct",
)

STRING_ROW_FIELDS = (
    "name", "brand", "source", "socket", "form_factor", "interface",
    "storage_type", "efficiency", "module_type", "panel_type", "color",
    "style", "switches", "connection", "tracking", "protocol", "resolution",
    "type", "model", "link", "source_url",
)


def _finite_number(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (OverflowError, ValueError):
            return None
        if math.isfinite(number):
            return value
        return None
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _clean_cache(data):
    """Drop malformed rows, normalize bad shapes and timestamps."""
    if not isinstance(data, dict):
        return data
    dropped = deduped = 0
    for key in DATA_KEYS:
        if key not in data:
            continue
        rows = data.get(key)
        if not isinstance(rows, list):
            data[key] = []
            continue
        good = []
        for row in rows:
            if not isinstance(row, dict):
                dropped += 1
                continue
            name = row.get("name")
            if not isinstance(name, str) or not name.strip():
                dropped += 1
                continue
            clean = dict(row)
            for field in STRING_ROW_FIELDS:
                if field in clean and clean[field] is not None and not isinstance(clean[field], str):
                    clean[field] = str(clean[field])
            for field in NUMERIC_ROW_FIELDS:
                if field in clean and clean[field] is not None:
                    clean[field] = _finite_number(clean[field])
            if key == "storage" and looks_like_hdd_name(clean.get("name")):
                # Existing snapshots from older importers mislabeled HDD/SAS
                # rows as SSDs; correct them on load.
                if clean.get("storage_type") == "SSD":
                    clean["storage_type"] = "HDD"
                if re.search(r"\bsas\b", str(clean.get("name") or ""), re.I):
                    clean["interface"] = "SAS"
            good.append(clean)
        seen = set()
        unique = []
        for row in good:
            ident = tuple(repr(row.get(k)) for k in PART_DEDUPE_KEYS)
            if ident in seen:
                deduped += 1
                continue
            seen.add(ident)
            unique.append(row)
        data[key] = unique
    if "_saved_at" in data:
        data["_saved_at"] = _finite_number(data.get("_saved_at"))
    if "_saved_at_iso" in data and data["_saved_at_iso"] is not None:
        if not isinstance(data["_saved_at_iso"], str):
            data["_saved_at_iso"] = None
    if dropped or deduped:
        logger.warning(
            "cache cleanup: dropped %d malformed, %d duplicate rows",
            dropped, deduped,
        )
    return data


_mem_cache = {}
_meta_cache = {}
MEM_CACHE_MAX_REGIONS = max(5, len(SUPPORTED_REGIONS))
META_CACHE_MAX_REGIONS = 64
HISTORY_MEM_MAX_REGIONS = max(5, len(SUPPORTED_REGIONS))
_cache_locks = {}
_cache_locks_guard = threading.Lock()
_cache_state_lock = threading.RLock()


def _meta_from_payload(payload):
    counts = {}
    for key in DATA_KEYS:
        value = payload.get(key)
        counts[key] = len(value) if isinstance(value, list) else 0
    return {
        "available": bool(payload),
        "saved_at": payload.get("_saved_at"),
        "saved_at_iso": payload.get("_saved_at_iso"),
        "counts": counts,
        "region": payload.get("_region"),
    }


def _evict_mem_cache():
    with _cache_state_lock:
        while len(_mem_cache) > MEM_CACHE_MAX_REGIONS:
            oldest = next(iter(_mem_cache))
            _mem_cache.pop(oldest, None)


def _store_meta(region, mtime, path, meta):
    with _cache_state_lock:
        _meta_cache.pop(region, None)
        _meta_cache[region] = (mtime, path, meta)
        while len(_meta_cache) > META_CACHE_MAX_REGIONS:
            oldest = next(iter(_meta_cache))
            if oldest == region:
                break
            _meta_cache.pop(oldest, None)


def cache_metadata(region="us"):
    """Return small metadata for a region without retaining its full cache.

    Used by /health so one poll does not decode and keep every regional
    snapshot in memory. A full cache is read transiently only when no matching
    in-memory entry or metadata is available (for example after a new gz file
    was written by the scheduled refresh).
    """
    region = _valid_region(region)
    base = _cache_path(region)
    candidates = []
    for path, is_gz in ((base, False), (base + ".gz", True)):
        try:
            if os.path.exists(path):
                candidates.append((os.path.getmtime(path), path, is_gz))
        except OSError:
            continue
    if not candidates:
        return {"available": False, "saved_at": None,
                "saved_at_iso": None, "counts": {}, "region": region}
    candidates.sort(key=lambda item: item[0], reverse=True)
    for mtime, path, is_gz in candidates:
        with _cache_state_lock:
            entry = _mem_cache.get(region)
            if entry and entry[0] == mtime and entry[2] == path:
                meta = _meta_from_payload(entry[1])
                _store_meta(region, mtime, path, meta)
                return dict(meta)
            meta_entry = _meta_cache.get(region)
            if meta_entry and meta_entry[0] == mtime and meta_entry[1] == path:
                return dict(meta_entry[2])
        try:
            if is_gz:
                with gzip.open(path, "rt", encoding="utf-8") as handle:
                    data = json.load(handle)
            else:
                with open(path, encoding="utf-8") as handle:
                    data = json.load(handle)
            if not isinstance(data, dict):
                logger.warning("cache %s is not a JSON object", path)
                continue
            data = _clean_cache(data)
        except Exception as exc:
            logger.warning("could not read cache metadata %s: %s", path, exc)
            continue
        meta = _meta_from_payload(data)
        _store_meta(region, mtime, path, meta)
        return dict(meta)
    return {"available": False, "saved_at": None,
            "saved_at_iso": None, "counts": {}, "region": region}


def _region_lock(region):
    with _cache_locks_guard:
        lock = _cache_locks.get(region)
        if lock is None:
            lock = _cache_locks[region] = threading.Lock()
        return lock


def load_cache(region="us"):
    region = _valid_region(region)
    with _region_lock(region):
        return _load_cache(region)


def _load_cache(region):
    p = _cache_path(region)
    candidates = []
    for path, is_gz in ((p, False), (p + ".gz", True)):
        try:
            if os.path.exists(path):
                candidates.append((os.path.getmtime(path), path, is_gz))
        except OSError:
            continue
    if not candidates:
        return None
    # Prefer the newest snapshot. A local JSON scrape can be older than the
    # gzipped snapshot committed by CI, and silently using it shows stale
    # prices. If the newest file is unreadable, fall back to the other one.
    candidates.sort(key=lambda item: item[0], reverse=True)
    for mtime, path, is_gz in candidates:
        with _cache_state_lock:
            entry = _mem_cache.get(region)
            if entry and entry[0] == mtime and entry[2] == path:
                _mem_cache.pop(region, None)
                _mem_cache[region] = entry
                return entry[1]
        try:
            if is_gz:
                with gzip.open(path, "rt", encoding="utf-8") as f:
                    data = json.load(f)
            else:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            if not isinstance(data, dict):
                logger.warning("cache %s is not a JSON object", path)
                continue
            data = _clean_cache(data)
            with _cache_state_lock:
                _mem_cache[region] = (mtime, data, path)
                _evict_mem_cache()
                _store_meta(region, mtime, path, _meta_from_payload(data))
            return data
        except Exception as exc:
            logger.warning("could not load cache %s: %s", path, exc)
            continue
    return None

def save_cache(payload, region="us"):
    region = _valid_region(region)
    with _region_lock(region):
        _save_cache(payload, region)


def _save_cache(payload, region):
    _ensure_dir()
    payload = _clean_cache(payload)
    preserve_saved_at = bool(payload.pop("_preserve_saved_at", False))
    if not preserve_saved_at:
        payload["_saved_at"] = time.time()
        payload["_saved_at_iso"] = datetime.now().isoformat(timespec="seconds")
    else:
        payload.setdefault("_saved_at", None)
        payload.setdefault("_saved_at_iso", None)
    payload["_region"] = region
    path = _cache_path(region)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    try:
        _store_meta(
            region, os.path.getmtime(path), path, _meta_from_payload(payload),
        )
    except OSError:
        pass

def is_stale(cache):
    if not cache:
        return True
    saved = _finite_number(cache.get("_saved_at"))
    if not saved:
        return True
    return (time.time() - saved) > CACHE_TTL

VARIANT_KEY_FIELDS = {
    "storage": ("capacity_gb", "storage_type", "interface", "form_factor"),
    "psu": ("wattage", "efficiency", "modular"),
    "memory": ("capacity_gb", "module_type", "modules", "speed_ghz"),
    "case": ("form_factor", "color", "side_panel"),
    "cooler": ("radiator_size", "decibels"),
}


def _category_from_data_key(key):
    return {"cpus": "cpu", "gpus": "gpu", "prebuilts": "prebuilt"}.get(key, key)


def _variant_key(key, row):
    """Stable identity for price maps/history when names repeat by variant."""
    if not isinstance(row, dict):
        return ""
    name = str(row.get("name") or "")
    category = _category_from_data_key(key)
    fields = VARIANT_KEY_FIELDS.get(category)
    if not fields:
        return name
    parts = [name]
    for field in fields:
        value = row.get(field)
        if value is not None and value != "":
            parts.append(f"{field}={value}")
    return "|".join(parts) if len(parts) > 1 else name


def variant_key(cat, row):
    key = {"cpu": "cpus", "gpu": "gpus", "prebuilt": "prebuilts"}.get(cat, cat)
    return _variant_key(key, row)


def _price_map(cache):
    m = {}
    if not cache:
        return m
    for k in DATA_KEYS:
        pm = {}
        for r in (cache.get(k) or []):
            if isinstance(r, dict) and r.get("name") and r.get("price") is not None:
                pm[_variant_key(k, r)] = r.get("price")
        if pm:
            m[k] = pm
    return m

def _evict_history_mem():
    # Caller holds _history_lock. Keep the most recently used regions only.
    while len(_history_mem) > HISTORY_MEM_MAX_REGIONS:
        oldest = next(iter(_history_mem))
        _history_mem.pop(oldest, None)


def _clean_history(data):
    """Keep only snapshots/price maps with safe dict/string shapes."""
    if not isinstance(data, list):
        return []
    cleaned = []
    for snap in data:
        if not isinstance(snap, dict):
            continue
        prices = snap.get("prices")
        if not isinstance(prices, dict):
            continue
        clean_prices = {}
        for key, group in prices.items():
            if not isinstance(group, dict):
                continue
            clean_group = {}
            for name, price in group.items():
                if not isinstance(name, str) or price is None:
                    continue
                number = _finite_number(price)
                if number is not None:
                    clean_group[name] = number
            if clean_group:
                clean_prices[key] = clean_group
        copy = dict(snap)
        copy["prices"] = clean_prices
        if "ts" in copy and copy["ts"] is not None:
            copy["ts"] = _finite_number(copy["ts"])
        cleaned.append(copy)
    return cleaned


def _load_history(region="us"):
    path = _history_path(region)
    candidates = []
    for candidate, is_gz in ((path, False), (path + ".gz", True)):
        try:
            if os.path.exists(candidate):
                candidates.append((os.path.getmtime(candidate), candidate, is_gz))
        except OSError:
            continue
    candidates.sort(key=lambda item: item[0], reverse=True)
    for mtime, candidate, is_gz in candidates:
        with _history_lock:
            cached = _history_mem.get(region)
            if cached and cached[0] == (candidate, mtime):
                # Refresh LRU position.
                _history_mem.pop(region, None)
                _history_mem[region] = cached
                return cached[1]
        try:
            if is_gz:
                with gzip.open(candidate, "rt", encoding="utf-8") as handle:
                    data = json.load(handle)
            else:
                with open(candidate, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
            if isinstance(data, list):
                data = _clean_history(data)
                with _history_lock:
                    _history_mem.pop(region, None)
                    _history_mem[region] = ((candidate, mtime), data)
                    _evict_history_mem()
                return data
        except Exception as exc:
            logger.warning("could not load price history %s: %s", candidate, exc)
            continue
    return []

def _save_history(h, region="us"):
    try:
        path = _history_path(region)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(h, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        with _history_lock:
            _history_mem.pop(region, None)
    except Exception as exc:
        logger.warning("could not save price history: %s", exc)

def _record_price_history(region, payload, retained_keys=(), today=None,
                          replace=True):
    """Write today's snapshot; replace on complete scrape, merge on partial."""
    from datetime import date
    today = today or date.today().isoformat()
    snap = {"date": today, "ts": time.time(), "region": region, "prices": {}}
    retained = set(retained_keys)
    for k, rows in (payload or {}).items():
        if not isinstance(rows, list) or k in retained:
            continue
        pm = {}
        for r in rows:
            if isinstance(r, dict) and r.get("name") and r.get("price") is not None:
                pm[_variant_key(k, r)] = r["price"]
        if pm:
            snap["prices"][k] = pm
    if not snap["prices"]:
        return False
    h = [entry for entry in (_load_history(region) or []) if isinstance(entry, dict)]
    if h and h[-1].get("date") == today:
        if replace:
            h[-1] = snap
        else:
            prices = h[-1].get("prices")
            if not isinstance(prices, dict):
                prices = {}
            prices.update(snap["prices"])
            h[-1]["prices"] = prices
            h[-1]["ts"] = snap["ts"]
    else:
        h.append(snap)
    _save_history(h[-365:], region)
    return True


HISTORY_KEY_BY_CAT = {"cpu": "cpus", "gpu": "gpus", "prebuilt": "prebuilts"}


def get_price_history(cat, name, region="us", variant=None):
    h = _load_history(_valid_region(region))
    key = HISTORY_KEY_BY_CAT.get(cat, cat)
    out = []
    for snap in h or []:
        if not isinstance(snap, dict):
            continue
        prices = snap.get("prices")
        if not isinstance(prices, dict):
            continue
        group = prices.get(key) or prices.get(cat)
        if not isinstance(group, dict):
            continue
        if variant:
            price = group.get(variant)
            if price is None and variant != name:
                # Backward compatibility with snapshots created before variant
                # keys were recorded.
                price = group.get(name)
        else:
            price = group.get(name)
            if price is None:
                matches = [
                    value for item_key, value in group.items()
                    if item_key.startswith(str(name) + "|")
                ]
                if len(matches) == 1:
                    price = matches[0]
        if price is not None and _finite_number(price) is not None:
            out.append({"ts": snap.get("ts"), "price": price})
    return out

MODERN_MERGE_KEYS = (
    "motherboard", "memory", "storage", "psu", "case", "network", "ups",
    "sound", "webcam", "speakers", "external_storage", "router",
    "thermal_paste", "surge_protector",
)


def _modern_key(key, row):
    """Merge identity; storage/PSU names repeat across capacities/wattages."""
    if key == "storage":
        return (row.get("name"), row.get("capacity_gb"))
    if key == "psu":
        return (row.get("name"), row.get("wattage"))
    return row.get("name")


def _merge_modern_parts(payload, mp):
    """Overlay curated rows on the scraped payload, replacing matching rows."""
    for key in MODERN_MERGE_KEYS:
        rows = payload.setdefault(key, [])
        manual = {}
        for r in (mp.get(key) or []):
            if isinstance(r, dict) and r.get("name"):
                row = dict(r)
                # Curated modern-parts rows and their Newegg links are USD.
                row["_usd"] = True
                manual[_modern_key(key, row)] = row
        for i, r in enumerate(rows):
            if isinstance(r, dict) and _modern_key(key, r) in manual:
                rows[i] = manual.pop(_modern_key(key, r))
        rows.extend(manual.values())


def _set_price_override(row, override, scorer):
    if not isinstance(row, dict) or not isinstance(override, dict) or not override.get("price"):
        return
    row["price"] = override["price"]
    row["price_source"] = override.get("source") or "Newegg"
    row["price_link"] = override.get("link")
    row["price_updated"] = override.get("updated")
    score = row.get(scorer)
    if score:
        row["value"] = round(score / row["price"], 2)


RETAIL_OVERRIDE_SOURCES = {"Newegg", "PCPartPicker"}
OVERRIDE_MAX_AGE = timedelta(days=7)


def _parse_utc(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _override_too_old_for_row(row, override):
    """Ignore an override that is much older than the row's fresh scrape.

    Overrides without timestamps keep legacy behaviour; the live scrape always
    stamps PassMark rows, so a month-old override cannot shadow a fresh pass.
    """
    if not isinstance(override, dict):
        return False
    override_ts = _parse_utc(override.get("updated"))
    row_ts = _parse_utc((row or {}).get("price_updated"))
    if override_ts is None or row_ts is None:
        return False
    return (row_ts - override_ts) > OVERRIDE_MAX_AGE


def _apply_price_overrides(payload, mp):
    """Apply curated Newegg CPU/GPU prices to the matching benchmark rows."""
    # Clear old retail override markers first so removed/changed matches don't
    # linger. PassMark's own scrape timestamp on rows without an override is
    # preserved so every priced CPU/GPU row still shows when it was refreshed.
    cleared_rows = []
    for key_name in ("cpus", "gpus"):
        for row in payload.get(key_name, []):
            if not isinstance(row, dict):
                continue
            if row.get("price_source") in RETAIL_OVERRIDE_SOURCES or row.get("price_link"):
                cleared_rows.append(row)
                row.pop("price_source", None)
                row.pop("price_link", None)
                row.pop("price_updated", None)

    cpu_groups = {}
    for override in list(mp.get("cpu_prices") or []) + list(mp.get("pcpp_cpu_prices") or []):
        if not isinstance(override, dict) or not override.get("key") or not override.get("price"):
            continue
        cpu_groups.setdefault(override["key"], []).append(override)
    if cpu_groups:
        for row in payload.get("cpus", []):
            if not isinstance(row, dict):
                continue
            candidates = [
                override for override in cpu_groups.get(cpu_model_key(row.get("name")), [])
                if not _override_too_old_for_row(row, override)
            ]
            match = min(candidates, key=lambda o: o["price"]) if candidates else None
            _set_price_override(row, match, "mark")

    gpu_groups = {}
    for override in list(mp.get("gpu_prices") or []) + list(mp.get("pcpp_gpu_prices") or []):
        if isinstance(override, dict) and override.get("key"):
            gpu_groups.setdefault(override["key"], []).append(override)

    for row in payload.get("gpus", []):
        if not isinstance(row, dict):
            continue
        candidates = gpu_groups.get(gpu_model_key(row.get("name")), [])
        if not candidates:
            continue
        candidates = [
            override for override in candidates
            if not _override_too_old_for_row(row, override)
        ]
        if not candidates:
            continue
        row_vram = row.get("vram_gb")
        if row_vram is None:
            m = re.search(r"(\d+)\s*GB", row.get("name") or "", re.I)
            row_vram = int(m.group(1)) if m else None
        matching = []
        if row_vram is not None:
            matching = [o for o in candidates if o.get("vram_gb") == row_vram]
            if not matching:
                # A variant with different VRAM is a different product. Skip
                # rather than attaching a 12 GB price to a 16 GB card.
                continue
        else:
            vrams = {o.get("vram_gb") for o in candidates}
            if len(vrams) == 1:
                matching = candidates
            else:
                matching = [o for o in candidates if o.get("vram_gb") is None]
                if len(matching) != 1:
                    continue
        match = min(matching, key=lambda o: o.get("price") or 1e9) if matching else None
        _set_price_override(row, match, "score")

    # If an override was removed from modern_parts while applying overrides to an
    # already-overridden cache row, the old price is no longer trustworthy and
    # there is no stored benchmark base price to restore; clear it so the row is
    # repriced on the next scrape instead of keeping the stale override price.
    for row in cleared_rows:
        if not row.get("price_source"):
            row["price"] = None
            row["value"] = None


def _convert_row_price(key, row, rate):
    """Convert one USD-native row to the region currency and refresh derived values."""
    price = row.get("price")
    if not isinstance(price, (int, float)) or price <= 0:
        return
    price = round(price * rate, 2)
    row["price"] = price
    category = {"cpus": "cpu", "gpus": "gpu", "prebuilts": "prebuilt"}.get(key, key)
    if category == "cpu":
        if row.get("mark"):
            row["value"] = round(row["mark"] / price, 2)
    elif category == "gpu":
        if row.get("score"):
            row["value"] = round(row["score"] / price, 2)
    elif category in ("memory", "storage", "external_storage"):
        capacity = row.get("capacity_gb")
        if capacity:
            row["price_per_gb"] = round(price / capacity, 4)
            row["value"] = round(capacity / price, 4)
    elif category == "psu":
        wattage = row.get("wattage")
        if wattage:
            row["price_per_watt"] = round(price / wattage, 4)
            row["value"] = round(wattage / price, 4)
    elif category == "ups":
        capacity = row.get("capacity_va") or row.get("capacity_w")
        if capacity:
            row["value"] = round(capacity / price, 4)
    else:
        row["value"] = round(1.0 / price, 4)
    row.pop("_usd", None)


def _do_scrape(region="us"):
    region = _valid_region(region)
    if region not in SUPPORTED_REGIONS:
        return {
            "region": region, "ok": False, "partial": False, "stale": True,
            "fresh_rows": 0, "kept_previous": [],
            "errors": {"region": "unsupported region"},
            "saved_at": None,
        }
    try:
        cache = load_cache(region)
        old_prices = _price_map(cache) if cache else {}
        from scrapers.passmark import scrape_cpus, scrape_gpus
        from scrapers.pcpp import scrape_parts
        payload = {}
        source_stats = {}
        source_errors = {}
        try:
            rows = scrape_cpus()
            if not isinstance(rows, list):
                raise ValueError("CPU scraper returned a non-list result")
            payload["cpus"] = rows
            source_stats["cpu"] = len(rows)
        except Exception as e:
            payload["cpus"] = []
            payload["cpu_error"] = str(e)
            source_stats["cpu"] = 0
            source_errors["cpu"] = str(e)
        # merge core counts / socket / tdp from PCPartPicker where possible
        try:
            from scrapers.pcpp import scrape_cpu_cores
            import re
            def _norm(n):
                n = (n or "").lower()
                n = re.sub(r"@\s*[\d\.]+\s*ghz", "", n)
                n = re.sub(r"\s+", " ", n).strip()
                return n
            def _token(n):
                toks = re.findall(r"[A-Za-z0-9][A-Za-z0-9\-]*", n or "")
                cand = [t for t in toks if any(c.isdigit() for c in t)]
                return max(cand, key=len).lower() if cand else None
            pp_items = scrape_cpu_cores(region)
            core_map = {}
            socket_map = {}
            tdp_map = {}
            for item in pp_items:
                nm = _norm(item.get("name"))
                core_map[nm] = item.get("cores")
                socket_map[nm] = item.get("socket")
                tdp_map[nm] = item.get("tdp")
                t = _token(item.get("name"))
                if t:
                    core_map.setdefault(t, item.get("cores"))
                    socket_map.setdefault(t, item.get("socket"))
                    tdp_map.setdefault(t, item.get("tdp"))
            for c in payload.get("cpus", []):
                nm = _norm(c.get("name"))
                tk = _token(c.get("name"))
                if c.get("cores") is None:
                    cores = core_map.get(nm)
                    if cores is None:
                        cores = core_map.get(tk)
                    c["cores"] = cores
                if c.get("socket") is None:
                    c["socket"] = socket_map.get(nm) or socket_map.get(tk)
                if c.get("tdp") is None:
                    c["tdp"] = tdp_map.get(nm) or tdp_map.get(tk)
        except Exception as e:
            logger.warning("CPU core merge failed: %s", e)
            payload["cpu_core_error"] = str(e)
        # merge cores/threads/socket/tdp from a bundled TechPowerUp snapshot
        # (avoids 403s on hosted environments where TechPowerUp blocks datacenter IPs)
        try:
            import json as _json
            tp_path = os.path.join(os.path.dirname(__file__), "datasets", "cpu_cores.json")
            if os.path.exists(tp_path):
                with open(tp_path, encoding="utf-8") as f:
                    tp_data = _json.load(f)
                import re
                def _norm2(n):
                    n = (n or "").lower()
                    n = re.sub(r"@\s*[\d\.]+\s*ghz", "", n)
                    n = re.sub(r"\s+", " ", n).strip()
                    return n
                def _token2(n):
                    toks = re.findall(r"[A-Za-z0-9][A-Za-z0-9\-]*", n or "")
                    cand = [t for t in toks if any(c.isdigit() for c in t)]
                    return max(cand, key=len).lower() if cand else None
                tp_map = {}
                for name, item in tp_data.items():
                    tp_map[_norm2(name)] = item
                    t = _token2(name)
                    if t:
                        tp_map.setdefault(t, item)
                for c in payload.get("cpus", []):
                    it = tp_map.get(_norm2(c.get("name"))) or tp_map.get(_token2(c.get("name")))
                    if not it:
                        continue
                    if c.get("cores") is None and it.get("cores") is not None:
                        c["cores"] = it.get("cores")
                    if c.get("threads") is None and it.get("threads") is not None:
                        c["threads"] = it.get("threads")
                    if c.get("socket") is None and it.get("socket"):
                        c["socket"] = it.get("socket")
                    if c.get("tdp") is None and it.get("tdp") is not None:
                        c["tdp"] = it.get("tdp")
        except Exception as e:
            logger.warning("TechPowerUp merge failed: %s", e)
        try:
            rows = scrape_gpus()
            if not isinstance(rows, list):
                raise ValueError("GPU scraper returned a non-list result")
            payload["gpus"] = rows
            source_stats["gpu"] = len(rows)
        except Exception as e:
            logger.warning("GPU scrape failed: %s", e)
            payload["gpus"] = []
            payload["gpu_error"] = str(e)
            source_stats["gpu"] = 0
            source_errors["gpu"] = str(e)
        # merge vram/length from PCPartPicker where matched (by chipset)
        try:
            from scrapers.pcpp import scrape_gpu_specs
            spec_map = {}
            for s in scrape_gpu_specs(region):
                if s.get("chipset"):
                    spec_map[s["chipset"].lower().strip()] = s
            for g in payload.get("gpus", []):
                if not isinstance(g, dict):
                    continue
                g.setdefault("vram_gb", None)
                g.setdefault("length", None)
                sp = spec_map.get((g.get("name") or "").lower().strip())
                if sp:
                    if g["vram_gb"] is None:
                        g["vram_gb"] = sp.get("vram_gb")
                    if g["length"] is None:
                        g["length"] = sp.get("length")
        except Exception as e:
            logger.warning("GPU spec merge failed: %s", e)
            payload["gpu_spec_error"] = str(e)
        try:
            parts = scrape_parts(region)
            if not isinstance(parts, dict):
                raise ValueError("PCPartPicker scraper returned a non-object result")
            payload.update(parts)
            source_stats["parts"] = sum(
                len(rows) for rows in parts.values() if isinstance(rows, list)
            )
        except Exception as e:
            logger.warning("PCPartPicker scrape failed: %s", e)
            payload["parts_error"] = str(e)
            source_stats["parts"] = 0
            source_errors["parts"] = str(e)
        # merge curated modern parts (AM5/LGA1700 boards, DDR5 memory, current NVMe/PSUs)
        try:
            mp_path = os.path.join(os.path.dirname(__file__), "datasets", "modern_parts.json")
            if os.path.exists(mp_path):
                with open(mp_path, encoding="utf-8") as f:
                    mp = json.load(f)
                _merge_modern_parts(payload, mp)
                _apply_price_overrides(payload, mp)
        except Exception as e:
            logger.warning("modern parts merge failed: %s", e)
        try:
            from scrapers.prebuilt import scrape_prebuilts
            rows = scrape_prebuilts()
            if not isinstance(rows, list):
                raise ValueError("Prebuilt scraper returned a non-list result")
            payload["prebuilts"] = rows
            source_stats["prebuilt"] = len(rows)
        except Exception as e:
            logger.warning("Prebuilt scrape failed: %s", e)
            payload["prebuilts"] = []
            payload["prebuilt_error"] = str(e)
            source_stats["prebuilt"] = 0
            source_errors["prebuilt"] = str(e)
        for k in DATA_KEYS:
            payload.setdefault(k, [])
        # Convert USD-native sources before the keep-old merge. Retained rows
        # are already in the region currency and must never be converted twice.
        rate = _fx_rate(region)
        cur = REGION_CURRENCY.get(region, "USD")
        payload["_currency"] = cur
        payload["_currency_symbol"] = CURRENCY_SYMBOL.get(cur, "$")
        payload["_fx_ok"] = rate is not None
        usd_keys = {"cpus", "gpus", "prebuilts"}
        fx_kept = []
        for key in DATA_KEYS:
            rows = payload.get(key) or []
            has_usd = key in usd_keys or any(
                isinstance(row, dict) and row.get("_usd") for row in rows
            )
            if not has_usd:
                continue
            if rate is None:
                old_rows = (cache or {}).get(key) or []
                if old_rows:
                    # Keep already-converted previous rows instead of nulling
                    # every USD-native price during an FX outage.
                    payload[key] = copy.deepcopy(old_rows)
                    fx_kept.append(key)
                    continue
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    if key not in usd_keys and not row.get("_usd"):
                        continue
                    row["price"] = None
                    row["value"] = None
                    if "price_per_gb" in row:
                        row["price_per_gb"] = None
                    if "price_per_watt" in row:
                        row["price_per_watt"] = None
                    row.pop("_usd", None)
            else:
                if rate != 1.0:
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        if key not in usd_keys and not row.get("_usd"):
                            continue
                        _convert_row_price(key, row, rate)
                for row in rows:
                    if isinstance(row, dict):
                        row.pop("_usd", None)
        # keep the last good data for any source that failed or came back much smaller
        kept = list(fx_kept)
        for k in DATA_KEYS:
            new_rows = payload.get(k) or []
            old_rows = (cache or {}).get(k) or []
            if old_rows and len(new_rows) < 0.5 * len(old_rows):
                payload[k] = copy.deepcopy(old_rows)
                if k not in kept:
                    kept.append(k)
        payload["_kept_previous"] = kept
        # Annotate price change vs previous scrape. Retained rows keep their
        # previous metadata and are separate copies so live cache objects are
        # never mutated by another request thread.
        retained = set(kept)
        for k, rows in payload.items():
            if not isinstance(rows, list) or k in retained:
                continue
            prev = old_prices.get(k, {})
            for r in rows:
                if not isinstance(r, dict):
                    continue
                old = prev.get(_variant_key(k, r))
                r["prev_price"] = old
                if old is not None and r.get("price") is not None and old:
                    r["price_change_pct"] = round((r["price"] - old) / old * 100, 2)
                else:
                    r["price_change_pct"] = None
        fresh_data = sum(source_stats.values()) > 0
        partial = bool(source_errors or kept)
        complete = fresh_data and not partial
        if not complete:
            # Total failure or a partial failure (some source errored or a
            # category was retained from an older snapshot). Keep previous
            # rows, mark the snapshot stale, preserve the prior timestamp and
            # never pretend the retained category was freshly observed.
            payload["_stale"] = True
            if partial and fresh_data:
                payload["_partial_refresh"] = True
            payload["_refresh_failed_at"] = time.time()
            payload["_refresh_errors"] = dict(source_errors)
            if cache and cache.get("_saved_at") is not None:
                payload["_saved_at"] = cache.get("_saved_at")
                payload["_saved_at_iso"] = cache.get("_saved_at_iso")
            else:
                payload["_saved_at"] = None
                payload["_saved_at_iso"] = None
            payload["_preserve_saved_at"] = True
        # Keep one canonical price-history snapshot per day, per region. A
        # complete same-day refresh replaces today's snapshot; a partial refresh
        # merges fresh categories and leaves retained categories untouched.
        if fresh_data:
            try:
                _record_price_history(region, payload, kept, replace=complete)
            except Exception as exc:
                logger.warning("could not update price history: %s", exc)
        save_cache(payload, region)
        return {
            "region": region,
            "ok": bool(complete),
            "partial": bool(partial and fresh_data),
            "stale": not complete,
            "fresh_rows": sum(source_stats.values()),
            "kept_previous": list(kept),
            "errors": dict(source_errors),
            "saved_at": payload.get("_saved_at"),
        }
    finally:
        pass

def get_data(force=False, region="us"):
    """Serve stored data; refresh on a schedule (/api/scrape), not on every page view."""
    region = _valid_region(region)
    if region not in SUPPORTED_REGIONS:
        # Unsupported regional codes must not start untracked scrapes or load
        # stale local files that would degrade /health.
        return None
    cache = load_cache(region)
    if (not force) and cache and not is_stale(cache):
        return cache
    if cache is not None and not force:
        # Stale but usable: show it while the scheduled job refreshes in the background.
        return cache
    # No cache yet, or an explicit refresh: start a background scrape for this
    # region. Multiple regions can be gathered at once.
    with _scrape_lock:
        thread = _scrape_threads.get(region)
        if thread is None or not thread.is_alive():
            thread = threading.Thread(target=_do_scrape, args=(region,), daemon=True)
            _scrape_threads[region] = thread
            thread.start()
    return cache

def is_scraping(region=None):
    with _scrape_lock:
        threads = list(_scrape_threads.values())
        if region:
            thread = _scrape_threads.get(_valid_region(region))
            return thread is not None and thread.is_alive()
        return any(thread.is_alive() for thread in threads)

def cache_info(cache):
    if not cache:
        return {"saved_at": None, "counts": {}, "notes": []}
    counts = {}
    for k in DATA_KEYS:
        v = cache.get(k)
        counts[k] = len(v) if isinstance(v, list) else 0
    notes = []
    if cache.get("_fx_ok") is False:
        notes.append("Currency conversion is unavailable right now, so CPU and GPU prices are hidden for this region.")
    kept = cache.get("_kept_previous") or []
    if kept:
        notes.append("Some sources failed on the last refresh, so the last good data is shown for: " + ", ".join(kept) + ".")
    if cache.get("_stale"):
        notes.append("The last refresh did not obtain fresh data; showing retained data.")
    return {"saved_at": cache.get("_saved_at_iso"), "counts": counts, "notes": notes}
