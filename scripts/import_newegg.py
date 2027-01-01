import csv, glob, json, os, re, sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
sys.path.insert(0, ROOT)
from scripts import cache_files
from scripts.import_modern_parts import parse_storage as parse_storage_row, _capacity_gb
from ranking import cpu_model_key, gpu_model_key, cpu_socket


def _num(s):
    if s is None:
        return None
    m = re.search(r"-?\d[\d,]*(?:\.\d+)?", str(s))
    return float(m.group(0).replace(",", "")) if m else None


def _write_json(path, payload, indent=None):
    cache_files.write_json(path, payload, indent=indent)


def _match(pattern, value, flags=re.I):
    m = re.search(pattern, value or "", flags)
    return m


ACCESSORY_RE = re.compile(
    r"\b(?:cpu\s*cooler|heatsink|water\s*block|backplate|support\s*bracket|"
    r"vertical\s*mount|gpu\s*adapter|cable|stand|for\s+(?:intel|amd|nvidia|geforce|radeon))\b",
    re.I,
)


def _int_match(pattern, value, flags=re.I):
    m = _match(pattern, value, flags)
    return int(float(m.group(1))) if m else None


def _row_name(row):
    return re.sub(r"\s*\(\d{1,2}\)\s*$", "", (row.get("Name") or "").strip()).strip()


def _row_price(row):
    raw = str(row.get("Price") or "").replace("Add", "").replace("Out of stock", "")
    m = re.search(r"[\d,]+\.\d{2}", raw)
    return float(m.group(0).replace(",", "")) if m else None


def _is_used(name):
    return bool(re.search(
        r"^\s*(?:refurbished|used(?:\s*-\s*[a-z ]+)?|renewed|open\s*box|pre-?owned|returned|2nd\s*hand|scratch)\b",
        name or "", re.I))


_BRAND_PREFIXES = (
    ("g.skill", "G.SKILL"), ("gskill", "G.SKILL"), ("corsair", "CORSAIR"),
    ("kingston", "Kingston"), ("team group", "Team Group"), ("teamgroup", "Team Group"),
    ("team ", "Team"), ("crucial", "Crucial"), ("v-color", "V-COLOR"),
    ("patriot", "Patriot"), ("owc", "OWC"), ("gigastone", "Gigastone"),
    ("silicon power", "Silicon Power"), ("sandisk", "SanDisk"),
    ("western digital", "Western Digital"), ("wd_black", "Western Digital"),
    ("wd blue", "Western Digital"), ("wd ", "Western Digital"), ("seagate", "Seagate"),
    ("toshiba", "Toshiba"), ("hgst", "HGST"), ("asus", "ASUS"), ("msi", "MSI"),
    ("gigabyte", "GIGABYTE"), ("asrock", "ASRock"), ("sapphire", "SAPPHIRE"),
    ("xfx", "XFX"), ("pny", "PNY"), ("zotac", "Zotac"), ("evga", "EVGA"),
    ("powercolor", "PowerColor"), ("intel", "Intel"), ("amd", "AMD"),
    ("nvidia", "NVIDIA"), ("fractal", "Fractal Design"), ("thermaltake", "Thermaltake"),
    ("antec", "Antec"), ("nzxt", "NZXT"), ("lian li", "Lian Li"),
    ("phanteks", "Phanteks"), ("montech", "Montech"), ("deepcool", "DeepCool"),
    ("cooler master", "Cooler Master"), ("silverstone", "SilverStone"),
    ("seasonic", "Seasonic"), ("super flower", "Super Flower"),
    ("be quiet", "be quiet!"), ("fsp", "FSP"), ("apevia", "Apevia"),
    ("avolusion", "Avolusion"), ("apricorn", "Apricorn"), ("synology", "Synology"),
    ("dell", "Dell"), ("micron", "Micron"), ("lexar", "Lexar"), ("kioxia", "Kioxia"),
    ("sk hynix", "SK hynix"), ("klevv", "KLEVV"), ("biwin", "Biwin"),
    ("fanxiang", "Fanxiang"), ("gudga", "GUDGA"), ("kingspec", "KingSpec"),
    ("kingfast", "KingFast"), ("huadisk", "HUADISK"),
)


def _brand_from_name(name):
    clean = re.sub(
        r"^\s*(?:refurbished|used(?:\s*-\s*[a-z ]+)?|renewed|open\s*box|pre-?owned|returned|2nd\s*hand|scratch)\s+",
        "", name or "", flags=re.I)
    low = clean.lower()
    for prefix, brand in _BRAND_PREFIXES:
        if low.startswith(prefix):
            return brand
    return clean.split()[0] if clean else None


def _common(row, category, name, price, brand=None):
    link = (row.get("Link") or "").strip()
    rating = (row.get("Rating") or "").replace("(", "").replace(")", "").strip()
    promo = (row.get("Promo") or "").strip()
    return {
        "category": category,
        "brand": brand or _brand_from_name(name),
        "model": None,
        "name": name,
        "price": price,
        "source": "Newegg",
        "source_url": link,
        "link": link,
        "rating": rating or None,
        "promo": promo or None,
    }


def _socket(name):
    for pattern, value in (
        (r"\bAM5\b", "AM5"), (r"\bAM4\b", "AM4"),
        (r"\bLGA\s*(1200|1700|1851)\b", None),
        (r"\bsTR5\b", "sTR5"), (r"\bTR4\b", "TR4"),
    ):
        m = re.search(pattern, name or "", re.I)
        if m:
            return f"LGA{m.group(1)}" if value is None else value
    return None


def _board_form_factor(name):
    if re.search(r"micro\s*-?\s*atx|matx", name or "", re.I):
        return "Micro ATX"
    if re.search(r"mini\s*-?\s*itx|\bitx\b", name or "", re.I):
        return "Mini ITX"
    if re.search(r"\be-?atx\b", name or "", re.I):
        return "E-ATX"
    if re.search(r"\batx\b", name or "", re.I):
        return "ATX"
    return None


def _case_form_factor(name):
    base = None
    if re.search(r"micro\s*-?\s*atx|matx", name or "", re.I):
        base = "MicroATX"
    elif re.search(r"mini\s*-?\s*itx|\bitx\b", name or "", re.I):
        base = "Mini ITX"
    elif re.search(r"\be-?atx\b", name or "", re.I):
        base = "E-ATX"
    elif re.search(r"\batx\b", name or "", re.I):
        base = "ATX"
    if not base:
        return None
    size = None
    if re.search(r"full\s*-?\s*tower", name or "", re.I):
        size = "Full Tower"
    elif re.search(r"mid\s*-?\s*tower", name or "", re.I):
        size = "Mid Tower"
    elif re.search(r"mini\s*-?\s*tower", name or "", re.I):
        size = "Mini Tower"
    return " ".join(part for part in (base, size) if part)


def _color(name):
    for color in ("Black", "White", "Pink", "Blue", "Red", "Green", "Grey", "Gray",
                  "Silver", "Wood", "Walnut"):
        if re.search(rf"\b{color}\b", name or "", re.I):
            return color
    return None


def _external_interface(name):
    m = re.search(r"USB\s*3\.[012](?:\s*Gen\s*[12])?", name or "", re.I)
    if m:
        return m.group(0).upper()
    m = re.search(r"Thunderbolt\s*[34]", name or "", re.I)
    if m:
        return m.group(0)
    if re.search(r"USB-?C", name or "", re.I):
        return "USB-C"
    if re.search(r"\bUSB\b", name or "", re.I):
        return "USB"
    return None


def _wireless(name):
    n = name.lower()
    for pat, label in [
        (r"wi-?fi\s*7|802\.11be|\bbe\d{3,4}\b", "Wi-Fi 7"),
        (r"wi-?fi\s*6e|802\.11ax.*6e", "Wi-Fi 6E"),
        (r"wi-?fi\s*6|802\.11ax|\bax\d{3,4}\b", "Wi-Fi 6"),
        (r"wi-?fi\s*5|802\.11ac|\bac\d{3,4}\b", "Wi-Fi 5"),
        (r"802\.11n|\bn\d{3,4}\b", "Wi-Fi 4"),
    ]:
        if re.search(pat, n):
            return label
    return None


def _bands(name):
    n = name.lower()
    if "quad" in n and "band" in n:
        return "Quad-Band"
    if "tri" in n and "band" in n:
        return "Tri-Band"
    if "dual" in n and "band" in n:
        return "Dual-Band"
    if "single" in n and "band" in n:
        return "Single-Band"
    return None


def _speed(name):
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:gbps|g\s*bps|gb/s)", name, re.I)
    return m.group(1) + " Gbps" if m else None


def _ports(name):
    m = re.search(r"(\d+)\s*[x×]\s*(\d+(?:\.\d+)?)\s*g\b", name, re.I)
    if m:
        return f"{m.group(1)}x {m.group(2)}G"
    if re.search(r"\b10g\b", name, re.I):
        return "10G"
    if re.search(r"\b2\.5g\b", name, re.I):
        return "2.5G"
    if re.search(r"gigabit", name, re.I):
        return "Gigabit"
    return None


def parse_surge(row):
    name = (row.get("Name") or "").strip()
    price = _num(row.get("Price"))
    if not name or price is None:
        return None
    link = (row.get("Link") or "").strip()
    rating = (row.get("Rating") or "").replace("(", "").replace(")", "").strip() or None
    promo = (row.get("Promo") or "").strip() or None
    m_out = re.search(r"(\d+)\s*(?:outlet|outlets)", name, re.I)
    m_j = re.search(r"(\d[\d,]*)\s*(?:joule|joules|j)\b", name, re.I)
    outlets = int(m_out.group(1)) if m_out else None
    joules = int(m_j.group(1).replace(",", "")) if m_j else None
    return {
        "category": "surge_protector",
        "brand": name.split()[0] if name else None,
        "model": None,
        "name": name,
        "price": price,
        "source": "Newegg",
        "source_url": link,
        "link": link,
        "rating": rating,
        "promo": promo,
        "outlets": outlets,
        "joule_rating": joules,
        "value": round(1.0 / price, 4) if price else None,
    }


def parse_thermal(row):
    name = (row.get("Name") or "").strip()
    price = _num(row.get("Price"))
    if not name or price is None:
        return None
    link = (row.get("Link") or "").strip()
    rating = (row.get("Rating") or "").replace("(", "").replace(")", "").strip() or None
    promo = (row.get("Promo") or "").strip() or None
    return {
        "category": "thermal_paste",
        "brand": name.split()[0] if name else None,
        "model": None,
        "name": name,
        "price": price,
        "source": "Newegg",
        "source_url": link,
        "link": link,
        "rating": rating,
        "promo": promo,
        "value": round(1.0 / price, 4) if price else None,
    }


def parse_router(row):
    name = (row.get("Name") or "").strip()
    price = _num(row.get("Price"))
    if not name or price is None:
        return None
    link = (row.get("Link") or "").strip()
    rating = (row.get("Rating") or "").replace("(", "").replace(")", "").strip() or None
    promo = (row.get("Promo") or "").strip() or None
    return {
        "category": "router",
        "brand": name.split()[0] if name else None,
        "model": None,
        "name": name,
        "price": price,
        "source": "Newegg",
        "source_url": link,
        "link": link,
        "rating": rating,
        "promo": promo,
        "wireless_standard": _wireless(name),
        "bands": _bands(name),
        "speed": _speed(name),
        "ports": _ports(name),
        "value": round(1.0 / price, 4) if price else None,
    }


_VOLATILE_FIELDS = {"prev_price", "price_change_pct"}


def _dataset_row(row):
    return {k: v for k, v in row.items() if k not in _VOLATILE_FIELDS}


def _storage_brand(name):
    clean = re.sub(r"^(?:refurbished|renewed|used)\s+", "", name or "", flags=re.I)
    low = clean.lower()
    for prefix, brand in (
        ("wd_black", "Western Digital"),
        ("wd blue", "Western Digital"),
        ("wd ", "Western Digital"),
        ("western digital", "Western Digital"),
        ("team group", "Team Group"),
        ("teamgroup", "Team Group"),
        ("samsung", "Samsung"),
        ("silicon power", "Silicon Power"),
        ("sandisk", "SanDisk"),
        ("kingspec", "KingSpec"),
        ("kingfast", "KingFast"),
        ("huadisk", "HUADISK"),
    ):
        if low.startswith(prefix):
            return brand
    return clean.split()[0] if clean else None


def _looks_like_storage(name):
    n = name or ""
    if re.search(r"\bSSD\b|NVMe|M\.2|Solid State|SATA|\bHDD\b|Hard Drive", n, re.I):
        return True
    if not re.search(r"\b\d+(?:\.\d+)?\s*(?:GB|TB)\b", n, re.I):
        return False
    if re.search(r"PCI-?e|PCI Express", n, re.I):
        return True
    return bool(re.search(r"2\.5\s*(?:\"|inch|in\b)|3\.5\s*(?:\"|inch|in\b)", n, re.I))


def parse_storage(row):
    name = _row_name(row)
    if not name or _is_used(name):
        return None
    r = parse_storage_row(row)
    if not r:
        return None
    link = (row.get("Link") or "").strip()
    rating = (row.get("Rating") or "").replace("(", "").replace(")", "").strip()
    r["source"] = "Newegg"
    r["source_url"] = link or r["source_url"]
    r["link"] = link
    r["rating"] = rating or None
    r["promo"] = (row.get("Promo") or "").strip() or None
    r["brand"] = _storage_brand(r["name"])
    return r


PC_SPEED = {
    38400: 4800, 41600: 5200, 44800: 5600, 48000: 6000,
    51200: 6400, 56000: 7000, 57600: 7200, 60000: 7500, 64000: 8000,
}


def parse_cpu(row):
    name = _row_name(row)
    if not name or _is_used(name) or ACCESSORY_RE.search(name):
        return None
    if re.search(r"\boem\b|\btray\b|\bbulk\b", name, re.I):
        return None
    key = cpu_model_key(name)
    if not key:
        return None
    price = _row_price(row)
    if not price or price < 30:
        return None
    brand = ("AMD" if re.search(r"\b(?:amd|ryzen|threadripper|epyc)\b", name, re.I)
             else "Intel" if re.search(r"\bintel\b", name, re.I) else None)
    row_out = _common(row, "cpu", name, price, brand)
    row_out.update({
        "key": key,
        "socket": cpu_socket(name),
        "cores": _int_match(r"(\d+)\s*-\s*cores?\b", name) or _int_match(r"(\d+)\s*cores?\b", name),
        "threads": _int_match(r"(\d+)\s*-\s*threads?\b", name) or _int_match(r"(\d+)\s*threads?\b", name),
        "tdp": _int_match(r"(\d+)\s*W\b", name),
    })
    return row_out


def parse_gpu(row):
    name = _row_name(row)
    if not name or _is_used(name) or ACCESSORY_RE.search(name):
        return None
    key = gpu_model_key(name)
    if not key:
        return None
    price = _row_price(row)
    if not price or price < 50:
        return None
    brand = ("NVIDIA" if re.search(r"geforce|rtx|gtx|\bnvidia\b", name, re.I)
             else "AMD" if re.search(r"radeon|\brx\b|\bamd\b", name, re.I)
             else "Intel" if re.search(r"\barc\b|\bintel\b", name, re.I) else None)
    row_out = _common(row, "gpu", name, price, brand)
    row_out.update({
        "key": key,
        "vram_gb": _int_match(r"(\d+)\s*GB\s*GDDR", name) or _int_match(r"(\d+)\s*GB", name),
    })
    return row_out


def parse_memory(row):
    name = _row_name(row)
    if not name or _is_used(name):
        return None
    if not re.search(r"ddr[45]|pc[45]", name, re.I):
        return None
    if re.search(r"ecc|registered|so-?dimm|sodimm|laptop|notebook|260-pin", name, re.I):
        return None
    price = _row_price(row)
    if not price or price < 5:
        return None
    mtype = "DDR5" if re.search(r"ddr5|pc5", name, re.I) else "DDR4"
    cap_match = (_match(r"(\d+(?:\.\d+)?)\s*GB\s*(?:\(|DDR|PC|\bRAM\b)", name)
                 or _match(r"(\d+(?:\.\d+)?)\s*GB", name))
    cap = _capacity_gb(cap_match.group(1)) if cap_match else None
    mm = _match(r"\((\d+)\s*[xX]\s*(\d+(?:\.\d+)?)\s*GB\)", name)
    modules = int(mm.group(1)) if mm else None
    module_size = float(mm.group(2)) if mm else None
    if cap is None and modules and module_size:
        cap = round(modules * module_size, 2)
    if not cap:
        return None
    speed = _int_match(r"ddr[45]\s*-?\s*(\d{3,5})", name)
    if not speed:
        pc = _int_match(r"pc[45]\s*(\d{4,5})", name)
        speed = PC_SPEED.get(pc) if pc else None
    cas = _int_match(r"\bCL\s*(\d+)", name) or _int_match(r"\bCAS\s*(?:Latency)?\s*(\d+)", name)
    ppb = round(price / cap, 4)
    row_out = _common(row, "memory", name, price)
    row_out.update({
        "module_type": mtype,
        "modules": modules,
        "module_size_gb": module_size,
        "capacity_gb": cap,
        "speed_ghz": round(speed / 1000.0, 2) if speed else None,
        "cas_timing": cas,
        "price_per_gb": ppb,
        "value": round(1.0 / ppb, 4),
        "spec_key": (_brand_from_name(name), mtype, cap, speed, modules, cas),
    })
    return row_out


def parse_motherboard(row):
    name = _row_name(row)
    if not name or _is_used(name):
        return None
    if not re.search(r"motherboard|mainboard", name, re.I):
        return None
    price = _row_price(row)
    if not price or price < 40:
        return None
    socket = _socket(name)
    if not socket:
        return None
    row_out = _common(row, "motherboard", name, price)
    row_out.update({
        "socket": socket,
        "form_factor": _board_form_factor(name),
        "ram_slots": _int_match(r"(\d)\s*(?:x\s*)?dimm", name),
        "max_ram_gb": _int_match(r"(?:max(?:imum)?\s*(?:memory|ram)?\s*)(\d+)\s*GB", name),
        "value": round(1.0 / price, 4),
    })
    return row_out


def parse_case(row):
    name = _row_name(row)
    if not name or _is_used(name):
        return None
    if not re.search(r"\bcase\b|chassis|tower", name, re.I):
        return None
    price = _row_price(row)
    if not price or price < 20:
        return None
    form_factor = _case_form_factor(name)
    if not form_factor:
        return None
    row_out = _common(row, "case", name, price)
    row_out.update({
        "form_factor": form_factor,
        "color": _color(name),
        "psu_wattage": _int_match(r"(\d{3,4})\s*W\s*(?:PSU|power supply)", name),
        "side_panel": "Tempered Glass" if re.search(r"tempered\s*glass", name, re.I) else None,
        "internal_bays": None,
        "external_bays": None,
        "value": round(1.0 / price, 4),
    })
    return row_out


def parse_psu(row):
    name = _row_name(row)
    if not name or _is_used(name):
        return None
    price = _row_price(row)
    if not price or price < 20:
        return None
    if re.search(r"cable-?less|cables?\s+sold\s+separately|unit only|\bbare\b", name, re.I):
        return None
    wattage = _int_match(r"\b(\d{3,4})\s*W\b", name)
    if not wattage or wattage < 300:
        return None
    grade = _match(r"(titanium|platinum|gold|silver|bronze)", name)
    if not grade:
        return None
    efficiency = "80+ " + grade.group(1).capitalize()
    low = name.lower()
    if "non-modular" in low or "non modular" in low or "fixed cable" in low:
        modular = "No"
    elif "semi-modular" in low or "semi modular" in low:
        modular = "Semi"
    elif "full" in low or "fully modular" in low:
        modular = "Full"
    else:
        modular = None
    atx = _match(r"ATX\s*3\.([01])", name)
    ppw = round(price / wattage, 4)
    row_out = _common(row, "psu", name, price)
    row_out.update({
        "wattage": wattage,
        "efficiency": efficiency,
        "modular": modular,
        "form_factor": "SFX" if re.search(r"\bSFX\b", name, re.I) else "ATX",
        "atx_version": f"3.{atx.group(1)}" if atx else None,
        "price_per_watt": ppw,
        "value": round(wattage / price, 4),
    })
    return row_out


def parse_external(row):
    name = _row_name(row)
    if not name or _is_used(name):
        return None
    if not re.search(r"external|portable|usb|desktop\s+hard\s+drive", name, re.I):
        return None
    price = _row_price(row)
    if not price or price < 10:
        return None
    capacity = _capacity_gb(name)
    if not capacity or capacity < 100:
        return None
    typ = ("Portable SSD" if re.search(r"ssd", name, re.I) and re.search(r"portable", name, re.I)
           else "External HDD" if re.search(r"\bhdd\b|hard\s+drive", name, re.I)
           else "External Drive")
    ppb = round(price / capacity, 4)
    row_out = _common(row, "external_storage", name, price)
    row_out.update({
        "type": typ,
        "interface": _external_interface(name),
        "capacity_gb": capacity,
        "price_per_gb": ppb,
        "color": _color(name),
        "value": round(1.0 / ppb, 4),
    })
    return row_out


def _category_from_filename(path):
    base = os.path.basename(path).lower()
    if any(word in base for word in (
        "cooler", "heatsink", "monitor", "keyboard", "mouse", "headphone",
        "accessor", "webcam", "speaker", "fan",
    )):
        return None
    if "thermal" in base:
        return "thermal_paste"
    if "surge" in base:
        return "surge_protector"
    if "cpu" in base or "processor" in base:
        return "cpu"
    if "memory" in base:
        return "memory"
    if "external-hard" in base:
        return "external_storage"
    if "internal-hard" in base or "ssd" in base or "storage" in base:
        return "storage"
    if "motherboard" in base:
        return "motherboard"
    if "gpu" in base or "graphics" in base or "video-card" in base:
        return "gpu"
    if "case" in base or "chassis" in base:
        return "case"
    if "power-suppl" in base or "psu" in base:
        return "psu"
    if "router" in base:
        return "router"
    return None


def _dedupe_rows(rows, key_fn):
    best = {}
    for r in rows:
        key = key_fn(r)
        if key not in best or (r.get("price") or 1e9) < (best[key].get("price") or 1e9):
            best[key] = r
    return list(best.values())


def _merge_rows(existing, incoming, key_fn, fields, value_fn):
    index = {key_fn(m): i for i, m in enumerate(existing)}
    for m in incoming:
        key = key_fn(m)
        if key in index:
            old = existing[index[key]]
            old["price"] = m["price"]
            for field in fields:
                if m.get(field) is not None:
                    old[field] = m[field]
            if m.get("link"):
                old["link"] = m["link"]
                old["source_url"] = m["link"]
            for field in ("rating", "promo"):
                if m.get(field):
                    old[field] = m[field]
            old["source"] = "Newegg"
            old["price_source"] = "Newegg"
            old["price_link"] = old.get("link") or old.get("source_url")
            old["price_updated"] = m.get("price_updated") or datetime.now(timezone.utc).isoformat()
            old["value"] = value_fn(old)
        else:
            m.setdefault("price_source", "Newegg")
            m.setdefault("price_link", m.get("link") or m.get("source_url"))
            m.setdefault("price_updated", datetime.now(timezone.utc).isoformat())
            existing.append(m)
            index[key] = len(existing) - 1


def main(paths):
    routers = []
    thermals = []
    surges = []
    storages = []
    memories = []
    motherboards = []
    cases = []
    psus = []
    externals = []
    cpus = {}
    gpus = {}
    for path in paths:
        category = _category_from_filename(path)
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            headers = [h or "" for h in (reader.fieldnames or [])]
            if "Name" not in headers or "Price" not in headers:
                print("skip (not Newegg CSV):", path)
                continue
            for row in reader:
                name = row.get("Name") or ""
                if category == "cpu":
                    r = parse_cpu(row)
                    if r:
                        prev = cpus.get(r["key"])
                        if prev is None or r["price"] < prev["price"]:
                            cpus[r["key"]] = r
                elif category == "gpu":
                    r = parse_gpu(row)
                    if r:
                        key = (r["key"], r.get("vram_gb"))
                        prev = gpus.get(key)
                        if prev is None or r["price"] < prev["price"]:
                            gpus[key] = r
                elif category == "memory":
                    r = parse_memory(row)
                    if r:
                        memories.append(r)
                elif category == "motherboard":
                    r = parse_motherboard(row)
                    if r:
                        motherboards.append(r)
                elif category == "case":
                    r = parse_case(row)
                    if r:
                        cases.append(r)
                elif category == "psu":
                    r = parse_psu(row)
                    if r:
                        psus.append(r)
                elif category == "external_storage":
                    r = parse_external(row)
                    if r:
                        externals.append(r)
                elif category == "storage":
                    r = parse_storage(row)
                    if r:
                        storages.append(r)
                elif category == "thermal_paste":
                    r = parse_thermal(row)
                    if r:
                        thermals.append(r)
                elif category == "surge_protector":
                    r = parse_surge(row)
                    if r:
                        surges.append(r)
                elif category == "router":
                    r = parse_router(row)
                    if r:
                        routers.append(r)
                elif _looks_like_storage(name):
                    r = parse_storage(row)
                    if r:
                        storages.append(r)
                else:
                    continue

    memories = _dedupe_rows(memories, lambda r: r.get("spec_key"))
    motherboards = _dedupe_rows(motherboards, lambda r: r.get("name"))
    cases = _dedupe_rows(cases, lambda r: r.get("name"))
    psus = _dedupe_rows(psus, lambda r: (r.get("name"), r.get("wattage")))
    externals = _dedupe_rows(externals, lambda r: r.get("name"))
    storages = _dedupe_rows(storages, lambda r: (r.get("name"), r.get("capacity_gb")))

    print("Parsed", len(cpus), "CPU offers,", len(gpus), "GPU offers,",
          len(memories), "memory,", len(motherboards), "motherboards,",
          len(cases), "cases,", len(psus), "PSUs,", len(externals), "external drives,",
          len(storages), "storage,", len(routers), "routers,",
          len(thermals), "thermal pastes,", len(surges), "surge protectors")

    cache_paths = cache_files.existing_cache_paths(DATA_DIR, "us")
    if not cache_paths:
        print("no cache file found in", DATA_DIR)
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
        existing = data.get("router", [])
        names = {m.get("name"): i for i, m in enumerate(existing)}
        for r in routers:
            if r["name"] in names:
                old = existing[names[r["name"]]]
                old["price"] = r["price"]
                if r.get("link"):
                    old["link"] = r["link"]
                    old["source_url"] = r["link"]
                if r.get("rating"):
                    old["rating"] = r["rating"]
                if r.get("promo"):
                    old["promo"] = r["promo"]
                if old.get("price"):
                    old["value"] = round(1.0 / old["price"], 4)
            else:
                existing.append(r)
                names[r["name"]] = len(existing) - 1
        data["router"] = existing
        existing_t = data.get("thermal_paste", [])
        names_t = {m.get("name"): i for i, m in enumerate(existing_t)}
        for r in thermals:
            if r["name"] in names_t:
                old = existing_t[names_t[r["name"]]]
                old["price"] = r["price"]
                if r.get("link"):
                    old["link"] = r["link"]
                    old["source_url"] = r["link"]
                if r.get("rating"):
                    old["rating"] = r["rating"]
                if r.get("promo"):
                    old["promo"] = r["promo"]
                if old.get("price"):
                    old["value"] = round(1.0 / old["price"], 4)
            else:
                existing_t.append(r)
                names_t[r["name"]] = len(existing_t) - 1
        data["thermal_paste"] = existing_t
        existing_s = data.get("surge_protector", [])
        names_s = {m.get("name"): i for i, m in enumerate(existing_s)}
        for r in surges:
            if r["name"] in names_s:
                old = existing_s[names_s[r["name"]]]
                old["price"] = r["price"]
                if r.get("link"):
                    old["link"] = r["link"]
                    old["source_url"] = r["link"]
                if r.get("outlets"):
                    old["outlets"] = r["outlets"]
                if r.get("joule_rating"):
                    old["joule_rating"] = r["joule_rating"]
                if old.get("price"):
                    old["value"] = round(1.0 / old["price"], 4)
            else:
                existing_s.append(r)
                names_s[r["name"]] = len(existing_s) - 1
        data["surge_protector"] = existing_s
        existing_mem = data.get("memory", [])
        _merge_rows(
            existing_mem, memories, lambda m: m.get("name"),
            ("module_type", "modules", "module_size_gb", "capacity_gb", "speed_ghz",
             "cas_timing", "price_per_gb", "brand"),
            lambda m: round(1.0 / m["price_per_gb"], 4) if m.get("price_per_gb") else None,
        )
        data["memory"] = existing_mem
        existing_mb = data.get("motherboard", [])
        _merge_rows(
            existing_mb, motherboards, lambda m: m.get("name"),
            ("socket", "form_factor", "ram_slots", "max_ram_gb", "brand"),
            lambda m: round(1.0 / m["price"], 4) if m.get("price") else None,
        )
        data["motherboard"] = existing_mb
        existing_case = data.get("case", [])
        _merge_rows(
            existing_case, cases, lambda m: m.get("name"),
            ("form_factor", "color", "psu_wattage", "side_panel", "brand"),
            lambda m: round(1.0 / m["price"], 4) if m.get("price") else None,
        )
        data["case"] = existing_case
        existing_psu = data.get("psu", [])
        _merge_rows(
            existing_psu, psus, lambda m: (m.get("name"), m.get("wattage")),
            ("wattage", "efficiency", "modular", "form_factor", "atx_version",
             "price_per_watt", "brand"),
            lambda m: round((m.get("wattage") or 0) / m["price"], 4) if m.get("price") else None,
        )
        data["psu"] = existing_psu
        existing_ext = data.get("external_storage", [])
        _merge_rows(
            existing_ext, externals, lambda m: m.get("name"),
            ("type", "interface", "capacity_gb", "price_per_gb", "color", "brand"),
            lambda m: round(1.0 / m["price_per_gb"], 4) if m.get("price_per_gb") else None,
        )
        data["external_storage"] = existing_ext
        existing_storage = data.get("storage", [])
        keys_storage = {(m.get("name"), m.get("capacity_gb")): i for i, m in enumerate(existing_storage)}
        for r in storages:
            key = (r["name"], r.get("capacity_gb"))
            if key in keys_storage:
                old = existing_storage[keys_storage[key]]
                old["price"] = r["price"]
                for k in ("capacity_gb", "storage_type", "interface", "form_factor",
                          "brand", "link", "rating", "promo", "source"):
                    if r.get(k):
                        old[k] = r[k]
                old["source_url"] = r["source_url"]
                if old.get("price") and old.get("capacity_gb"):
                    old["price_per_gb"] = round(old["price"] / old["capacity_gb"], 4)
                    old["value"] = round(1.0 / old["price_per_gb"], 4)
            else:
                existing_storage.append(r)
                keys_storage[key] = len(existing_storage) - 1
        data["storage"] = existing_storage
        _write_json(path, data)
        updated_caches += 1
        print("updated", fn)
    if not updated_caches:
        print("no readable cache file updated")
        return 1

    # sync supplemental dataset
    try:
        src = cache_files.find_cache(DATA_DIR, "us")
        if not src:
            raise FileNotFoundError(
                f"no cache file found in {DATA_DIR}"
            )
        d = cache_files.load_json(src)
        out_path = os.path.join(ROOT, "datasets", "modern_parts.json")
        try:
            with open(out_path, encoding="utf-8") as f:
                mp = json.load(f)
        except Exception:
            mp = {}
        mp["router"] = [_dataset_row(m) for m in d.get("router", []) if m.get("source") in ("PCPartPicker (manual export)", "Newegg")]
        mp["thermal_paste"] = [_dataset_row(m) for m in d.get("thermal_paste", []) if m.get("source") in ("PCPartPicker (manual export)", "Newegg")]
        mp["surge_protector"] = [_dataset_row(m) for m in d.get("surge_protector", []) if m.get("source") in ("PCPartPicker (manual export)", "Newegg")]
        mp["storage"] = [_dataset_row(m) for m in d.get("storage", []) if m.get("source") in ("PCPartPicker (manual export)", "Newegg")]
        mp["memory"] = [_dataset_row(m) for m in d.get("memory", []) if m.get("source") in ("PCPartPicker (manual export)", "Newegg")]
        mp["motherboard"] = [_dataset_row(m) for m in d.get("motherboard", []) if m.get("source") in ("PCPartPicker (manual export)", "Newegg")]
        mp["case"] = [_dataset_row(m) for m in d.get("case", []) if m.get("source") in ("PCPartPicker (manual export)", "Newegg")]
        mp["psu"] = [_dataset_row(m) for m in d.get("psu", []) if m.get("source") in ("PCPartPicker (manual export)", "Newegg")]
        mp["external_storage"] = [_dataset_row(m) for m in d.get("external_storage", []) if m.get("source") in ("PCPartPicker (manual export)", "Newegg")]
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if cpus:
            mp["cpu_prices"] = [
                {"key": k, "name": r["name"], "price": r["price"], "link": r.get("link"),
                 "source": "Newegg", "updated": now}
                for k, r in sorted(cpus.items())
            ]
        if gpus:
            mp["gpu_prices"] = [
                {"key": r["key"], "vram_gb": r.get("vram_gb"), "name": r["name"],
                 "price": r["price"], "link": r.get("link"),
                 "source": "Newegg", "updated": now}
                for r in sorted(gpus.values(), key=lambda r: (r["key"], r.get("vram_gb") or 0))
            ]
        _write_json(out_path, mp, indent=2)
        print("updated datasets/modern_parts.json")

        # Apply CPU/GPU overrides immediately so the local app reflects them
        # without waiting for the next scrape.
        from cache import _apply_price_overrides
        for cache_path in cache_files.existing_cache_paths(DATA_DIR, "us"):
            cache_data = cache_files.load_json(cache_path)
            _apply_price_overrides(cache_data, mp)
            _write_json(cache_path, cache_data)
        print("applied CPU/GPU price overrides")
    except Exception as e:
        print("dataset sync failed:", e)
        return 1
    return 0


if __name__ == "__main__":
    paths = []
    for a in sys.argv[1:]:
        paths.extend(glob.glob(a) or [a])
    raise SystemExit(main(paths))
