import csv, glob, json, os, re, sys, argparse
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
DATASETS_DIR = os.path.join(ROOT, "datasets")
sys.path.insert(0, ROOT)
from scripts import cache_files


def _num(s):
    if s is None:
        return None
    m = re.search(r"-?\d[\d,]*(?:\.\d+)?", str(s))
    return float(m.group(0).replace(",", "")) if m else None


def _write_json(path, payload, indent=None):
    """Write JSON atomically so a crash cannot leave a half-written cache."""
    cache_files.write_json(path, payload, indent=indent)


def _refresh_price_metadata(old, incoming):
    """Replace stale retail link/source/timestamp when a CSV refreshes a price."""
    source = incoming.get("price_source") or incoming.get("source")
    if source:
        old["price_source"] = source
    else:
        old.pop("price_source", None)
    link = incoming.get("price_link") or incoming.get("link")
    if link:
        old["link"] = link
        old["price_link"] = link
    else:
        old.pop("price_link", None)
        old.pop("link", None)
    old["price_updated"] = (
        incoming.get("price_updated") or datetime.now(timezone.utc).isoformat()
    )


def _norm_key(key):
    return re.sub(r"[^a-z0-9]+", "_", str(key).strip().lower()).strip("_")


def _get(row, *keys):
    """Column lookup for templates and PCPartPicker exports.

    Keys are matched ignoring case, spaces, slashes and underscores, so
    "Form Factor", "form_factor" and "Form-Factor" all resolve to the same
    field.
    """
    lower = {_norm_key(k): v for k, v in row.items()}
    for key in keys:
        value = lower.get(_norm_key(key))
        if value not in (None, ""):
            return value
    return None


def _capacity_gb(value):
    text = str(value or "").strip()
    m = re.search(r"([\d,.]+)\s*(tb|gb)", text, re.I)
    if m:
        n = float(m.group(1).replace(",", ""))
        return round(n * 1000 if m.group(2).lower() == "tb" else n, 2)
    n = _num(text)
    return round(n, 2) if n is not None else None


def _interface(value):
    text = str(value or "").strip()
    low = text.lower()
    if not low:
        return None
    if "b+m" in low or "b + m" in low:
        return "M.2 (B+M)"
    if "sas" in low:
        return "SAS"
    if "sata" in low or "2.5" in low or "3.5" in low:
        return "SATA 6 Gb/s"
    if ("nvme" in low or "pcie" in low or "pci-e" in low
            or "pci express" in low or "pci-express" in low or "m.2" in low):
        return "M.2 (M)"
    return None


def _efficiency(value):
    text = str(value or "").strip()
    low = text.lower()
    for grade in ("titanium", "platinum", "gold", "silver", "bronze"):
        if grade in low:
            return "80+ " + grade.capitalize()
    return text or None


def _modular(value):
    text = str(value or "").strip()
    low = text.lower()
    if not low:
        return None
    if "full" in low:
        return "Full"
    if "semi" in low:
        return "Semi"
    if low in ("no", "none", "non-modular", "non modular"):
        return "No"
    return text


def _brand(row, name):
    brand = _get(row, "brand")
    if brand:
        return str(brand).strip()
    return name.split()[0] if name else None

def parse_mb(row):
    name = re.sub(r"\s*\(\d+\)\s*$", "", row.get("Name", "")).strip()
    socket = row.get("Socket / CPU", "").replace("Socket / CPU", "").strip()
    ff = row.get("Form Factor", "").replace("Form Factor", "").strip()
    maxram = _num(row.get("Memory Max", "").replace("Memory Max", ""))
    slots = _num(row.get("Memory Slots", "").replace("Memory Slots", ""))
    price = _num(row.get("Price", "").replace("Add", ""))
    if not name or not price or price <= 0:
        return None
    return {
        "category": "motherboard",
        "brand": name.split()[0] if name else None,
        "model": None,
        "name": name,
        "price": price,
        "source": "PCPartPicker (manual export)",
        "source_url": "https://pcpartpicker.com",
        "socket": socket,
        "form_factor": ff,
        "ram_slots": int(slots) if slots else None,
        "max_ram_gb": int(maxram) if maxram else None,
        "value": round(1.0 / price, 4) if price else None,
    }

def parse_case(row):
    name = re.sub(r"\s*\(\d+\)\s*$", "", str(_get(row, "name") or "")).strip()
    price = _num(str(_get(row, "price") or "").replace("Add", "").replace("Out of stock", ""))
    if not name or not price or price <= 0:
        return None
    return {
        "category": "case",
        "brand": _brand(row, name),
        "model": None,
        "name": name,
        "price": price,
        "source": "PCPartPicker (manual export)",
        "source_url": "https://pcpartpicker.com",
        "form_factor": str(_get(row, "type") or "").strip() or None,
        "color": str(_get(row, "color") or "").strip() or None,
        "psu_wattage": _num(_get(row, "power_supply")),
        "side_panel": str(_get(row, "side_panel") or "").strip() or None,
        "internal_bays": str(_get(row, "internal_3_5_bays") or "").strip() or None,
        "external_bays": str(_get(row, "external_5_25_bays") or "").strip() or None,
        "value": round(1.0 / price, 4),
    }


def parse_mem(row):
    name = re.sub(r"\s*\(\d+\)\s*$", "", row.get("Name", "")).strip()
    price = _num(row.get("Price", "").replace("Add", ""))
    if price is None:
        return None

    speed_raw = (row.get("Speed") or "").replace("Speed", "").strip()
    m = re.match(r"(DDR\d+)-(\d+)", speed_raw, re.I)
    mtype = m.group(1).upper() if m else (row.get("Type") or row.get("Memory Type") or "").replace("Memory Type", "").strip() or None
    speed_mhz = int(m.group(2)) if m else None
    speed_ghz = (speed_mhz / 1000.0) if speed_mhz else None

    modules_raw = (row.get("Modules") or row.get("Number of Modules") or "").replace("Modules", "").strip()
    mm = re.match(r"(\d+)\s*x\s*(\d+(?:\.\d+)?)\s*GB", modules_raw, re.I)
    modules = int(mm.group(1)) if mm else None
    modsize = float(mm.group(2)) if mm else None
    cap = round(modsize * modules, 2) if (modsize and modules) else None
    if cap is None:
        cap = _num(row.get("Capacity", "") or row.get("Total Capacity", ""))

    ppb = _num((row.get("Price / GB") or "").replace("Price / GB", ""))
    if ppb is None and price and cap:
        ppb = round(price / cap, 4)
    cas = _num((row.get("CAS Latency") or "").replace("CAS Latency", ""))

    return {
        "category": "memory",
        "brand": name.split()[0] if name else None,
        "model": None,
        "name": name,
        "price": price,
        "source": "PCPartPicker (manual export)",
        "source_url": "https://pcpartpicker.com",
        "module_type": mtype,
        "modules": modules,
        "module_size_gb": modsize,
        "capacity_gb": cap,
        "speed_ghz": speed_ghz,
        "cas_timing": cas,
        "price_per_gb": ppb,
        "value": round(1.0 / ppb, 4) if ppb else None,
    }

def parse_mb_template(row):
    name = re.sub(r"\s*\(\d{1,2}\)\s*$", "", str(_get(row, "name") or "")).strip()
    if not name or name.lower().startswith("example"):
        return None
    price = _num(str(_get(row, "price") or "").replace("Add", "").replace("Out of stock", ""))
    if not price or price <= 0:
        return None
    slots = _num(_get(row, "ram_slots"))
    max_ram = _num(_get(row, "max_ram_gb"))
    return {
        "category": "motherboard",
        "brand": _brand(row, name),
        "model": _get(row, "model") or None,
        "name": name,
        "price": price,
        "source": "PCPartPicker (manual export)",
        "source_url": "https://pcpartpicker.com",
        "socket": str(_get(row, "socket") or "").strip() or None,
        "form_factor": str(_get(row, "form_factor") or "").strip() or None,
        "ram_slots": int(slots) if slots else None,
        "max_ram_gb": int(max_ram) if max_ram else None,
        "value": round(1.0 / price, 4),
    }


def parse_mem_template(row):
    name = re.sub(r"\s*\(\d{1,2}\)\s*$", "", str(_get(row, "name") or "")).strip()
    if not name or name.lower().startswith("example"):
        return None
    price = _num(str(_get(row, "price") or "").replace("Add", "").replace("Out of stock", ""))
    if not price or price <= 0:
        return None
    modules = _num(_get(row, "modules"))
    modules = int(modules) if modules else None
    module_size = _num(_get(row, "module_size_gb"))
    capacity = _num(_get(row, "capacity_gb"))
    if capacity is None and modules and module_size:
        capacity = round(modules * module_size, 2)
    speed = _num(_get(row, "speed_ghz"))
    ppb = round(price / capacity, 4) if capacity else None
    return {
        "category": "memory",
        "brand": _brand(row, name),
        "model": _get(row, "model") or None,
        "name": name,
        "price": price,
        "source": "PCPartPicker (manual export)",
        "source_url": "https://pcpartpicker.com",
        "module_type": str(_get(row, "module_type") or "").strip().upper() or None,
        "modules": modules,
        "module_size_gb": module_size,
        "capacity_gb": capacity,
        "speed_ghz": speed,
        "cas_timing": _num(_get(row, "cas_timing")),
        "price_per_gb": ppb,
        "value": round(1.0 / ppb, 4) if ppb else None,
    }


def parse_storage(row):
    name = re.sub(r"\s*\(\d{1,2}\)\s*$", "", str(_get(row, "name") or "")).strip()
    if not name or name.lower().startswith("example"):
        return None
    price = _num(str(_get(row, "price") or "").replace("Add", "").replace("Out of stock", ""))
    if not price or price <= 0:
        return None

    capacity = _capacity_gb(_get(row, "capacity_gb", "capacity"))
    if capacity is None:
        capacity = _capacity_gb(name)
    interface = _interface(_get(row, "interface") or name)
    if interface is None and re.search(r"\bssd\b|solid\s*state", name, re.I) and not re.search(r"sata|2\.5|3\.5", name, re.I):
        interface = "M.2 (M)"
    storage_type = str(_get(row, "storage_type", "type") or "").strip() or None
    if storage_type:
        low = storage_type.lower()
        if "ssd" in low or "solid state" in low:
            storage_type = "SSD"
        elif "hdd" in low or "hard" in low or "sas" in low:
            storage_type = "HDD"
    if not storage_type:
        low_name = name.lower()
        is_ssd_name = bool(re.search(r"\bssd\b|solid\s*state", low_name))
        is_hdd_name = bool(re.search(
            r"\bhdd\b|hard\s*(?:disk\s*)?drive|\bhard\s+disk\b|"
            r"\b(?:5400|5900|7200|10000|15000)\s*rpm\b|\b7\.2k\s*rpm\b",
            low_name,
        ))
        has_sas = bool(re.search(r"\bsas\b", low_name))
        if is_ssd_name or "m.2" in low_name or "nvme" in low_name or interface == "M.2 (M)":
            storage_type = "SSD"
        elif (is_hdd_name or has_sas or interface == "SAS"
              or interface == "SATA 6 Gb/s"):
            storage_type = "HDD"
        else:
            # Unknown drives default to non-SSD so mechanical/enterprise units
            # cannot win SSD-only rankings.
            storage_type = "HDD"
    form_factor = str(_get(row, "form_factor") or "").strip() or None
    if not form_factor:
        low_name = name.lower()
        if "m.2" in low_name:
            form_factor = "M.2-2280"
        elif "3.5" in low_name:
            form_factor = '3.5"'
        elif "2.5" in low_name:
            form_factor = '2.5"'
    ppb = round(price / capacity, 4) if capacity else None

    return {
        "category": "storage",
        "brand": _brand(row, name),
        "model": _get(row, "model") or None,
        "name": name,
        "price": price,
        "source": "PCPartPicker (manual export)",
        "source_url": "https://pcpartpicker.com",
        "capacity_gb": capacity,
        "storage_type": storage_type,
        "interface": interface,
        "form_factor": form_factor,
        "price_per_gb": ppb,
        "value": round(1.0 / ppb, 4) if ppb else None,
    }


def parse_psu(row):
    name = re.sub(r"\s*\(\d{1,2}\)\s*$", "", str(_get(row, "name") or "")).strip()
    if not name or name.lower().startswith("example"):
        return None
    price = _num(str(_get(row, "price") or "").replace("Add", "").replace("Out of stock", ""))
    if not price or price <= 0:
        return None

    wattage = _num(_get(row, "wattage", "watts"))
    wattage = int(wattage) if wattage else None
    efficiency = _efficiency(_get(row, "efficiency", "efficiency_rating"))
    modular = _modular(_get(row, "modular"))
    form_factor = str(_get(row, "form_factor") or _get(row, "type") or "").strip() or "ATX"
    atx_raw = str(_get(row, "atx_version") or "").strip()
    atx_match = re.search(r"(\d+(?:\.\d+)?)", atx_raw)
    atx_version = atx_match.group(1) if atx_match else None
    if not atx_version:
        name_match = re.search(r"ATX\s*3\.([01])", name, re.I)
        atx_version = f"3.{name_match.group(1)}" if name_match else None
    ppw = round(price / wattage, 4) if wattage else None

    return {
        "category": "psu",
        "brand": _brand(row, name),
        "model": _get(row, "model") or None,
        "name": name,
        "price": price,
        "source": "PCPartPicker (manual export)",
        "source_url": "https://pcpartpicker.com",
        "wattage": wattage,
        "efficiency": efficiency,
        "modular": modular,
        "form_factor": form_factor,
        "atx_version": atx_version,
        "price_per_watt": ppw,
        "value": round(wattage / price, 4) if wattage else None,
    }


def parse_ups(row):
    name = re.sub(r"\s*\(\d+\)\s*$", "", row.get("Name", "")).strip()
    price = _num(row.get("Price", "").replace("Add", ""))
    if price is None:
        return None
    cap_w = _num((row.get("Capacity (W)") or "").replace("Capacity (W)", ""))
    cap_va = _num((row.get("Capacity (VA)") or "").replace("Capacity (VA)", ""))
    return {
        "category": "ups",
        "brand": name.split()[0] if name else None,
        "model": None,
        "name": name,
        "price": price,
        "source": "PCPartPicker (manual export)",
        "source_url": "https://pcpartpicker.com",
        "capacity_w": int(cap_w) if cap_w else None,
        "capacity_va": int(cap_va) if cap_va else None,
        "value": round((cap_va or cap_w or 0) / price, 4) if price else None,
    }

def parse_sound(row):
    name = re.sub(r"\s*\(\d+\)\s*$", "", row.get("Name", "")).strip()
    price_raw = row.get("Price", "").replace("Add", "").replace("Out of stock", "").strip()
    price = _num(price_raw)
    if price is None:
        return None
    channels = (row.get("Channels") or "").replace("Channels", "").strip() or None
    digital = (row.get("Digital Audio") or "").replace("Digital Audio", "").strip() or None
    snr = (row.get("SNR") or "").replace("SNR", "").strip() or None
    sample_rate = (row.get("Sample Rate") or "").replace("Sample Rate", "").strip() or None
    chipset = (row.get("Chipset") or "").replace("Chipset", "").strip() or None
    interface = (row.get("Interface") or "").replace("Interface", "").strip() or None
    return {
        "category": "sound",
        "brand": name.split()[0] if name else None,
        "model": None,
        "name": name,
        "price": price,
        "source": "PCPartPicker (manual export)",
        "source_url": "https://pcpartpicker.com",
        "channels": channels,
        "digital_audio": digital,
        "snr": snr,
        "sample_rate": sample_rate,
        "chipset": chipset,
        "interface": interface,
        "value": round(1.0 / price, 4) if price else None,
    }

def parse_webcam(row):
    name = re.sub(r"\s*\(\d+\)\s*$", "", row.get("Name", "")).strip()
    price = _num(row.get("Price", "").replace("Add", "").replace("Out of stock", ""))
    if price is None:
        return None
    resolution = (row.get("Resolution") or "").replace("Resolution", "").strip() or None
    connection = (row.get("Connection") or "").replace("Connection", "").strip() or None
    focus = (row.get("Focus Type") or "").replace("Focus Type", "").strip() or None
    fov = (row.get("FOV Angle") or "").replace("FOV Angle", "").strip() or None
    return {
        "category": "webcam",
        "brand": name.split()[0] if name else None,
        "model": None,
        "name": name,
        "price": price,
        "source": "PCPartPicker (manual export)",
        "source_url": "https://pcpartpicker.com",
        "resolution": resolution,
        "connection": connection,
        "focus_type": focus,
        "fov": fov,
        "value": round(1.0 / price, 4) if price else None,
    }

def parse_speakers(row):
    name = re.sub(r"\s*\(\d+\)\s*$", "", row.get("Name", "")).strip()
    price = _num(row.get("Price", "").replace("Add", "").replace("Out of stock", ""))
    if price is None:
        return None
    config = (row.get("Configuration") or "").replace("Configuration", "").strip() or None
    wattage = (row.get("Total Wattage") or "").replace("Total Wattage", "").strip() or None
    freq = (row.get("Frequency Response") or "").replace("Frequency Response", "").strip() or None
    color = (row.get("Color") or "").replace("Color", "").strip() or None
    return {
        "category": "speakers",
        "brand": name.split()[0] if name else None,
        "model": None,
        "name": name,
        "price": price,
        "source": "PCPartPicker (manual export)",
        "source_url": "https://pcpartpicker.com",
        "configuration": config,
        "total_wattage": wattage,
        "frequency_response": freq,
        "color": color,
        "value": round(1.0 / price, 4) if price else None,
    }

def parse_external(row):
    name = re.sub(r"\s*\(\d+\)\s*$", "", row.get("Name", "")).strip()
    price = _num(row.get("Price", "").replace("Add", "").replace("Out of stock", ""))
    if price is None:
        return None
    typ = (row.get("Type") or "").replace("Type", "").strip() or None
    interface = (row.get("Interface") or "").replace("Interface", "").strip() or None
    cap = _num((row.get("Capacity") or "").replace("Capacity", ""))
    ppb = _num((row.get("Price / GB") or "").replace("Price / GB", ""))
    if ppb is None and price and cap:
        ppb = round(price / cap, 4)
    color = (row.get("Color") or "").replace("Color", "").strip() or None
    return {
        "category": "external_storage",
        "brand": name.split()[0] if name else None,
        "model": None,
        "name": name,
        "price": price,
        "source": "PCPartPicker (manual export)",
        "source_url": "https://pcpartpicker.com",
        "type": typ,
        "interface": interface,
        "capacity_gb": cap,
        "price_per_gb": ppb,
        "color": color,
        "value": round(1.0 / ppb, 4) if ppb else (round(1.0 / price, 4) if price else None),
    }

def parse_router(row):
    name = re.sub(r"\s*\(\d+\)\s*$", "", row.get("Name", "")).strip()
    price = _num((row.get("Price") or "").replace("Add", "").replace("Out of stock", ""))
    if price is None:
        return None
    def _field(*keys):
        for k in keys:
            v = row.get(k)
            if v:
                return v.replace(k, "").strip() or None
        return None
    return {
        "category": "router",
        "brand": name.split()[0] if name else None,
        "model": None,
        "name": name,
        "price": price,
        "source": "PCPartPicker (manual export)",
        "source_url": "https://pcpartpicker.com",
        "wireless_standard": _field("Wireless Standard", "Protocol", "Wi-Fi"),
        "bands": _field("Bands", "Frequency"),
        "ports": _field("LAN Ports", "Ports"),
        "speed": _field("Speed", "Throughput"),
        "value": round(1.0 / price, 4) if price else None,
    }

def parse_network(row):
    name = re.sub(r"\s*\(\d+\)\s*$", "", row.get("Name", "")).strip()
    price = _num(row.get("Price", "").replace("Add", ""))
    if price is None:
        return None
    protocol = (row.get("Protocol") or "").replace("Protocol", "").strip() or None
    interface = (row.get("Interface") or "").replace("Interface", "").strip() or None
    color = (row.get("Color") or "").replace("Color", "").strip() or None
    return {
        "category": "network",
        "brand": name.split()[0] if name else None,
        "model": None,
        "name": name,
        "price": price,
        "source": "PCPartPicker (manual export)",
        "source_url": "https://pcpartpicker.com",
        "protocol": protocol,
        "interface": interface,
        "color": color,
        "value": round(1.0 / price, 4) if price else None,
    }

def main(paths, refresh_prices=False, region="us"):
    motherboards = []
    memories = []
    networks = []
    upses = []
    sounds = []
    webcams = []
    speakers = []
    externals = []
    routers = []
    storages = []
    psus = []
    cases = []
    for path in paths:
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            headers = reader.fieldnames or []
            hl = " ".join(h.lower() for h in headers)
            has_category = "category" in {h.lower() for h in headers}
            is_mem = ("modules" in hl and "speed" in hl) or "memory" in hl or "capacity" in hl or "type" in hl
            is_net = "protocol" in hl and "interface" in hl
            is_ups = "capacity (w)" in hl or "capacity (va)" in hl
            is_sound = "channels" in hl and "snr" in hl
            is_webcam = "resolution" in hl and "connection" in hl and "focus type" in hl
            is_speakers = "configuration" in hl and "total wattage" in hl
            is_external = "type" in hl and "interface" in hl and "capacity" in hl
            is_router = ("wireless standard" in hl or "lan ports" in hl or "throughput" in hl) and "price" in hl
            is_psu = "wattage" in hl and ("efficiency" in hl or "modular" in hl)
            is_storage = ("capacity" in hl and ("form factor" in hl or "price / gb" in hl)
                          and ("interface" in hl or "type" in hl))
            is_case = ("type" in hl and ("side panel" in hl or "power supply" in hl
                                         or "external volume" in hl))
            for row in reader:
                try:
                    cat = str(_get(row, "category") or "").strip().lower() if has_category else ""
                    if cat == "storage":
                        r = parse_storage(row)
                        if r:
                            storages.append(r)
                    elif cat == "psu":
                        r = parse_psu(row)
                        if r:
                            psus.append(r)
                    elif cat == "memory" and (_get(row, "module_type") or _get(row, "modules") or _get(row, "speed_ghz")):
                        r = parse_mem_template(row)
                        if r:
                            memories.append(r)
                    elif cat == "motherboard" and (_get(row, "socket") or _get(row, "ram_slots") or _get(row, "max_ram_gb")):
                        r = parse_mb_template(row)
                        if r:
                            motherboards.append(r)
                    elif is_psu:
                        r = parse_psu(row)
                        if r:
                            psus.append(r)
                    elif is_storage and not re.search(r"portable|external", str(_get(row, "type") or ""), re.I):
                        r = parse_storage(row)
                        if r:
                            storages.append(r)
                    elif is_case:
                        r = parse_case(row)
                        if r:
                            cases.append(r)
                    elif is_router:
                        r = parse_router(row)
                        if r:
                            routers.append(r)
                    elif is_external:
                        r = parse_external(row)
                        if r:
                            externals.append(r)
                    elif is_speakers:
                        r = parse_speakers(row)
                        if r:
                            speakers.append(r)
                    elif is_webcam:
                        r = parse_webcam(row)
                        if r:
                            webcams.append(r)
                    elif is_sound:
                        r = parse_sound(row)
                        if r:
                            sounds.append(r)
                    elif is_ups:
                        r = parse_ups(row)
                        if r:
                            upses.append(r)
                    elif is_net:
                        r = parse_network(row)
                        if r:
                            networks.append(r)
                    elif is_mem and ("Module" in str(headers) or "Capacity" in str(headers) or "Speed" in str(headers)):
                        r = parse_mem(row)
                        if r:
                            memories.append(r)
                    else:
                        r = parse_mb(row)
                        if r:
                            motherboards.append(r)
                except Exception as e:
                    print("skip row:", e)
    print(f"Parsed {len(motherboards)} motherboards, {len(memories)} memories, {len(storages)} storage, {len(psus)} PSUs, {len(cases)} cases, {len(networks)} network adapters, {len(upses)} UPS units, {len(sounds)} sound cards, {len(webcams)} webcams, {len(speakers)} speakers, {len(externals)} external storage, {len(routers)} routers")
    cache_paths = cache_files.existing_cache_paths(DATA_DIR, region)
    if not cache_paths:
        print("no cache file found for region", region, "in", DATA_DIR)
        return 1
    updated_caches = 0
    for path in cache_paths:
        fn = os.path.basename(path)
        try:
            data = cache_files.load_json(path)
        except Exception as exc:
            print("could not read cache", fn, ":", exc)
            continue
        if not isinstance(data, dict):
            continue
        existing_mb = data.get("motherboard", [])
        existing_case = data.get("case", [])
        existing_mem = data.get("memory", [])
        existing_storage = data.get("storage", [])
        existing_psu = data.get("psu", [])
        existing_net = data.get("network", [])
        existing_ups = data.get("ups", [])
        existing_sound = data.get("sound", [])
        existing_webcam = data.get("webcam", [])
        existing_speakers = data.get("speakers", [])
        existing_external = data.get("external_storage", [])
        existing_router = data.get("router", [])
        names_mb = {m.get("name"): i for i, m in enumerate(existing_mb)}
        for m in motherboards:
            if m["name"] in names_mb:
                if refresh_prices:
                    idx = names_mb[m["name"]]
                    old = existing_mb[idx]
                    old["price"] = m["price"]
                    _refresh_price_metadata(old, m)
                    old["source"] = m["source"]
                    old["source_url"] = m["source_url"]
                    if m.get("form_factor"):
                        old["form_factor"] = m["form_factor"]
                    if m.get("socket"):
                        old["socket"] = m["socket"]
                    if m.get("ram_slots"):
                        old["ram_slots"] = m["ram_slots"]
                    if m.get("max_ram_gb"):
                        old["max_ram_gb"] = m["max_ram_gb"]
                    if old.get("price"):
                        old["value"] = round(1.0 / old["price"], 4)
            else:
                existing_mb.append(m)
                names_mb[m["name"]] = len(existing_mb) - 1
        names_mem = {m.get("name"): i for i, m in enumerate(existing_mem)}
        for m in memories:
            if m["name"] in names_mem:
                if refresh_prices:
                    idx = names_mem[m["name"]]
                    old = existing_mem[idx]
                    old["price"] = m["price"]
                    _refresh_price_metadata(old, m)
                    old["source"] = m["source"]
                    old["source_url"] = m["source_url"]
                    if m.get("cas_timing"):
                        old["cas_timing"] = m["cas_timing"]
                    if m.get("module_type"):
                        old["module_type"] = m["module_type"]
                    if m.get("modules"):
                        old["modules"] = m["modules"]
                    if m.get("module_size_gb"):
                        old["module_size_gb"] = m["module_size_gb"]
                    if m.get("capacity_gb"):
                        old["capacity_gb"] = m["capacity_gb"]
                    if m.get("speed_ghz"):
                        old["speed_ghz"] = m["speed_ghz"]
                    if m.get("price_per_gb"):
                        old["price_per_gb"] = m["price_per_gb"]
                    if old.get("price_per_gb"):
                        old["value"] = round(1.0 / old["price_per_gb"], 4)
            else:
                existing_mem.append(m)
                names_mem[m["name"]] = len(existing_mem) - 1
        names_net = {m.get("name"): i for i, m in enumerate(existing_net)}
        for m in networks:
            if m["name"] in names_net:
                if refresh_prices:
                    idx = names_net[m["name"]]
                    old = existing_net[idx]
                    old["price"] = m["price"]
                    _refresh_price_metadata(old, m)
                    if m.get("protocol"):
                        old["protocol"] = m["protocol"]
                    if m.get("interface"):
                        old["interface"] = m["interface"]
                    if m.get("color"):
                        old["color"] = m["color"]
                    if old.get("price"):
                        old["value"] = round(1.0 / old["price"], 4)
            else:
                existing_net.append(m)
                names_net[m["name"]] = len(existing_net) - 1
        names_ups = {m.get("name"): i for i, m in enumerate(existing_ups)}
        for m in upses:
            if m["name"] in names_ups:
                if refresh_prices:
                    idx = names_ups[m["name"]]
                    old = existing_ups[idx]
                    old["price"] = m["price"]
                    _refresh_price_metadata(old, m)
                    if m.get("capacity_w"):
                        old["capacity_w"] = m["capacity_w"]
                    if m.get("capacity_va"):
                        old["capacity_va"] = m["capacity_va"]
                    if old.get("price"):
                        old["value"] = round((old.get("capacity_va") or old.get("capacity_w") or 0) / old["price"], 4)
            else:
                existing_ups.append(m)
                names_ups[m["name"]] = len(existing_ups) - 1
        names_sound = {m.get("name"): i for i, m in enumerate(existing_sound)}
        for m in sounds:
            if m["name"] in names_sound:
                if refresh_prices:
                    idx = names_sound[m["name"]]
                    old = existing_sound[idx]
                    old["price"] = m["price"]
                    _refresh_price_metadata(old, m)
                    if m.get("channels"):
                        old["channels"] = m["channels"]
                    if m.get("snr"):
                        old["snr"] = m["snr"]
                    if m.get("sample_rate"):
                        old["sample_rate"] = m["sample_rate"]
                    if m.get("interface"):
                        old["interface"] = m["interface"]
                    if m.get("chipset"):
                        old["chipset"] = m["chipset"]
                    if old.get("price"):
                        old["value"] = round(1.0 / old["price"], 4)
            else:
                existing_sound.append(m)
                names_sound[m["name"]] = len(existing_sound) - 1
        names_webcam = {m.get("name"): i for i, m in enumerate(existing_webcam)}
        for m in webcams:
            if m["name"] in names_webcam:
                if refresh_prices:
                    idx = names_webcam[m["name"]]
                    old = existing_webcam[idx]
                    old["price"] = m["price"]
                    _refresh_price_metadata(old, m)
                    if m.get("resolution"):
                        old["resolution"] = m["resolution"]
                    if m.get("connection"):
                        old["connection"] = m["connection"]
                    if old.get("price"):
                        old["value"] = round(1.0 / old["price"], 4)
            else:
                existing_webcam.append(m)
                names_webcam[m["name"]] = len(existing_webcam) - 1
        names_speakers = {m.get("name"): i for i, m in enumerate(existing_speakers)}
        for m in speakers:
            if m["name"] in names_speakers:
                if refresh_prices:
                    idx = names_speakers[m["name"]]
                    old = existing_speakers[idx]
                    old["price"] = m["price"]
                    _refresh_price_metadata(old, m)
                    if m.get("configuration"):
                        old["configuration"] = m["configuration"]
                    if m.get("total_wattage"):
                        old["total_wattage"] = m["total_wattage"]
                    if m.get("frequency_response"):
                        old["frequency_response"] = m["frequency_response"]
                    if old.get("price"):
                        old["value"] = round(1.0 / old["price"], 4)
            else:
                existing_speakers.append(m)
                names_speakers[m["name"]] = len(existing_speakers) - 1
        names_external = {m.get("name"): i for i, m in enumerate(existing_external)}
        for m in externals:
            if m["name"] in names_external:
                if refresh_prices:
                    idx = names_external[m["name"]]
                    old = existing_external[idx]
                    old["price"] = m["price"]
                    _refresh_price_metadata(old, m)
                    if m.get("type"):
                        old["type"] = m["type"]
                    if m.get("interface"):
                        old["interface"] = m["interface"]
                    if m.get("capacity_gb"):
                        old["capacity_gb"] = m["capacity_gb"]
                    if m.get("price_per_gb"):
                        old["price_per_gb"] = m["price_per_gb"]
                    if old.get("price_per_gb"):
                        old["value"] = round(1.0 / old["price_per_gb"], 4)
            else:
                existing_external.append(m)
                names_external[m["name"]] = len(existing_external) - 1
        names_router = {m.get("name"): i for i, m in enumerate(existing_router)}
        for m in routers:
            if m["name"] in names_router:
                if refresh_prices:
                    idx = names_router[m["name"]]
                    old = existing_router[idx]
                    old["price"] = m["price"]
                    _refresh_price_metadata(old, m)
                    for k in ("wireless_standard", "bands", "ports", "speed"):
                        if m.get(k):
                            old[k] = m[k]
                    if old.get("price"):
                        old["value"] = round(1.0 / old["price"], 4)
            else:
                existing_router.append(m)
                names_router[m["name"]] = len(existing_router) - 1
        keys_storage = {(m.get("name"), m.get("capacity_gb")): i for i, m in enumerate(existing_storage)}
        for m in storages:
            key = (m.get("name"), m.get("capacity_gb"))
            if key in keys_storage:
                if refresh_prices:
                    old = existing_storage[keys_storage[key]]
                    old["price"] = m["price"]
                    _refresh_price_metadata(old, m)
                    old["source"] = m["source"]
                    old["source_url"] = m["source_url"]
                    for k in ("capacity_gb", "storage_type", "interface", "form_factor"):
                        if m.get(k):
                            old[k] = m[k]
                    if old.get("price") and old.get("capacity_gb"):
                        old["price_per_gb"] = round(old["price"] / old["capacity_gb"], 4)
                        old["value"] = round(1.0 / old["price_per_gb"], 4)
            else:
                existing_storage.append(m)
                keys_storage[key] = len(existing_storage) - 1
        keys_psu = {(m.get("name"), m.get("wattage")): i for i, m in enumerate(existing_psu)}
        for m in psus:
            key = (m.get("name"), m.get("wattage"))
            if key in keys_psu:
                if refresh_prices:
                    old = existing_psu[keys_psu[key]]
                    old["price"] = m["price"]
                    _refresh_price_metadata(old, m)
                    old["source"] = m["source"]
                    old["source_url"] = m["source_url"]
                    for k in ("wattage", "efficiency", "modular", "form_factor", "atx_version"):
                        if m.get(k):
                            old[k] = m[k]
                    if old.get("price") and old.get("wattage"):
                        old["price_per_watt"] = round(old["price"] / old["wattage"], 4)
                        old["value"] = round(old["wattage"] / old["price"], 4)
            else:
                existing_psu.append(m)
                keys_psu[key] = len(existing_psu) - 1
        names_case = {m.get("name"): i for i, m in enumerate(existing_case)}
        for m in cases:
            if m["name"] in names_case:
                if refresh_prices:
                    old = existing_case[names_case[m["name"]]]
                    old["price"] = m["price"]
                    _refresh_price_metadata(old, m)
                    old["source"] = m["source"]
                    old["source_url"] = m["source_url"]
                    for k in ("form_factor", "color", "psu_wattage", "side_panel",
                              "internal_bays", "external_bays"):
                        if m.get(k) is not None:
                            old[k] = m[k]
                    old["value"] = round(1.0 / old["price"], 4)
            else:
                existing_case.append(m)
                names_case[m["name"]] = len(existing_case) - 1
        data["motherboard"] = existing_mb
        data["case"] = existing_case
        data["memory"] = existing_mem
        data["storage"] = existing_storage
        data["psu"] = existing_psu
        data["network"] = existing_net
        data["ups"] = existing_ups
        data["sound"] = existing_sound
        data["webcam"] = existing_webcam
        data["speakers"] = existing_speakers
        data["external_storage"] = existing_external
        data["router"] = existing_router
        _write_json(path, data)
        updated_caches += 1
        print("updated", fn)
    if not updated_caches:
        print("no readable cache file updated")
        return 1
    # keep supplemental dataset in sync
    if region != "us":
        print("skipped global datasets/modern_parts.json sync for", region)
        return 0
    try:
        out = os.path.join(DATASETS_DIR, "modern_parts.json")
        try:
            with open(out, encoding="utf-8") as f:
                mp = json.load(f)
        except (OSError, json.JSONDecodeError):
            mp = {}
        for key in ("motherboard", "memory", "storage", "psu", "case", "network",
                    "ups", "sound", "webcam", "speakers", "external_storage", "router"):
            mp[key] = []
        src = cache_files.find_cache(DATA_DIR, region)
        if not src:
            raise FileNotFoundError(
                f"no cache file found for region {region} in {DATA_DIR}"
            )
        d = cache_files.load_json(src)
        for m in d.get("motherboard", []):
            if m.get("source") in ("PCPartPicker (manual export)", "Newegg"):
                mp["motherboard"].append(m)
        for m in d.get("memory", []):
            if m.get("source") in ("PCPartPicker (manual export)", "Newegg"):
                mp["memory"].append(m)
        for m in d.get("storage", []):
            if m.get("source") in ("PCPartPicker (manual export)", "Newegg"):
                mp["storage"].append(m)
        for m in d.get("psu", []):
            if m.get("source") in ("PCPartPicker (manual export)", "Newegg"):
                mp["psu"].append(m)
        for m in d.get("case", []):
            if m.get("source") in ("PCPartPicker (manual export)", "Newegg"):
                mp["case"].append(m)
        for m in d.get("network", []):
            if m.get("source") in ("PCPartPicker (manual export)", "Newegg"):
                mp["network"].append(m)
        for m in d.get("ups", []):
            if m.get("source") in ("PCPartPicker (manual export)", "Newegg"):
                mp["ups"].append(m)
        for m in d.get("sound", []):
            if m.get("source") in ("PCPartPicker (manual export)", "Newegg"):
                mp["sound"].append(m)
        for m in d.get("webcam", []):
            if m.get("source") in ("PCPartPicker (manual export)", "Newegg"):
                mp["webcam"].append(m)
        for m in d.get("speakers", []):
            if m.get("source") in ("PCPartPicker (manual export)", "Newegg"):
                mp["speakers"].append(m)
        for m in d.get("external_storage", []):
            if m.get("source") in ("PCPartPicker (manual export)", "Newegg"):
                mp["external_storage"].append(m)
        for m in d.get("router", []):
            if m.get("source") in ("PCPartPicker (manual export)", "Newegg"):
                mp["router"].append(m)
        _write_json(out, mp, indent=2)
        print("updated datasets/modern_parts.json")
    except Exception as e:
        print("dataset sync failed:", e)
        return 1
    return 0

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Import curated current parts into the local cache and datasets/modern_parts.json.",
        epilog="Templates: modern_storage.template.csv, modern_psu.template.csv, "
               "modern_memory.template.csv, modern_motherboards.template.csv.",
    )
    parser.add_argument("paths", nargs="+", help="CSV templates or PCPartPicker exports")
    parser.add_argument("--refresh-prices", action="store_true",
                        help="update prices for existing rows instead of only appending new ones")
    parser.add_argument("--region", default="us",
                        help="cache region to update (default: us)")
    args = parser.parse_args()
    paths = []
    for a in args.paths:
        paths.extend(glob.glob(a) or [a])
    raise SystemExit(main(paths, refresh_prices=args.refresh_prices, region=args.region))