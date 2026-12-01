"""Promote conservative memory images from the inbox batch.

Matches cache memory rows by brand, DDR generation, total capacity, speed,
module kit layout, CAS latency and model tokens. One image is promoted per cache
part name (the main variant shown on the page).
"""
import argparse
import csv
import gzip
import json
import re
import sys
from collections import OrderedDict, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import collect_images  # noqa: E402

DEFAULT_MANIFEST = ROOT / "data" / "image_candidates" / "inbox" / "memory" / "manifest.csv"
DEFAULT_CACHE = ROOT / "data" / "cache_us.json.gz"

BRAND_RULES = [
    ("g.skill", "gskill"), ("g skill", "gskill"), ("gskill", "gskill"),
    ("corsair", "corsair"), ("kingston", "kingston"), ("crucial", "crucial"),
    ("team group", "teamgroup"), ("teamgroup", "teamgroup"),
    ("team", "teamgroup"), ("t-force", "teamgroup"),
    ("patriot", "patriot"), ("silicon power", "siliconpower"),
    ("adata", "adata"), ("xpg", "adata"), ("lexar", "lexar"),
    ("samsung", "samsung"), ("sk hynix", "skhynix"), ("hynix", "skhynix"),
    ("klevv", "klevv"), ("pny", "pny"), ("geil", "geil"),
    ("mushkin", "mushkin"), ("oloy", "oloy"), ("v-color", "vcolor"),
    ("vcolor", "vcolor"), ("predator", "predator"), ("avexir", "avexir"),
    ("panram", "panram"), ("ocz", "ocz"), ("super talent", "supertalent"),
]
BAD_RE = re.compile(
    r"\b(?:replacement|compatible\s+with|for\s+(?:Dell|HP|Lenovo|ASUS|MSI|"
    r"Gigabyte|ASRock|Intel|AMD)|NEMIX|Avarum|SO-?DIMM|SODIMM|notebook|"
    r"laptop|server|registered|buffered|fully\s+buffered|ECC\s+REG|"
    r"refurbished|used|open\s*box|renewed)\b",
    re.I,
)
VARIANTS = {"rgb", "white", "beast", "neo", "neox", "royal", "elite", "steel", "ii"}
GENERIC = {
    "memory", "ram", "kit", "desktop", "module", "modules", "dimm", "udimm",
    "288", "288pin", "288-pin", "pin", "xmp", "expo", "intel", "amd",
    "optimized", "ready", "for", "with", "and", "the", "pc", "computer",
    "gaming", "series", "edition", "model", "new", "ddr", "ddr2", "ddr3",
    "ddr4", "ddr5", "mhz", "ghz", "mt", "s", "cl", "c", "non", "ecc",
    "unbuffered", "voltage", "v", "timing", "cas", "latency", "color",
    "black", "silver", "red", "blue", "green", "gray", "grey",
    "heat", "spreader", "heatsink", "profile", "low", "tall",
    "dual", "channel", "single", "rank", "x8", "x16", "1rx8", "2rx8",
}
CAPACITY_VALUES = {2, 4, 8, 12, 16, 24, 32, 48, 64, 96, 128, 256}


def brand_of(name):
    low = (name or "").lower()
    for needle, label in BRAND_RULES:
        pattern = r"\b" + re.escape(needle).replace(r"\ ", r"\s*") + r"\b"
        if re.search(pattern, low):
            return label
    return None


def brand_from_field(value):
    raw = (value or "").strip().lower()
    compact = raw.replace(" ", "")
    for needle, label in BRAND_RULES:
        if raw == needle or compact == label or compact == needle.replace(" ", ""):
            return label
    return brand_of(value)


def kit_info(name):
    text = name or ""
    match = re.search(r"(\d+)\s*[xX]\s*(\d+)\s*GB", text)
    if match:
        modules, size = int(match.group(1)), int(match.group(2))
        return modules * size, modules, size
    match = re.search(r"(\d+)\s*GB\s*\((\d+)\s*[xX]\s*(\d+)\s*GB\)", text, re.I)
    if match:
        total, modules, size = int(match.group(1)), int(match.group(2)), int(match.group(3))
        if modules * size == total:
            return total, modules, size
    match = re.search(r"(?<!\d)(\d+)\s*GB\b", text, re.I)
    if match:
        return int(match.group(1)), None, None
    return None, None, None


def ddr_type(name):
    match = re.search(r"DDR\s*([2345])\b", name or "", re.I)
    return f"DDR{match.group(1)}" if match else None


def speed_ghz(name):
    text = name or ""
    match = re.search(r"(?<!\d)(\d{4,5})\s*(?:MHz|MT/s)\b", text, re.I)
    if match:
        return round(int(match.group(1)) / 1000, 2)
    match = re.search(r"\bDDR[45][-\s]*(\d{4,5})\b", text, re.I)
    if match:
        return round(int(match.group(1)) / 1000, 2)
    match = re.search(r"\bPC[45][-\s]*(\d{4,5})\b", text, re.I)
    if match:
        return round(int(match.group(1)) / 8 / 1000, 2)
    return None


def cas_latency(name):
    match = re.search(r"\bCL\s*(\d+)\b", name or "", re.I)
    return int(match.group(1)) if match else None


def color_of(name):
    low = (name or "").lower()
    if re.search(r"\bwhite\b", low):
        return "white"
    if re.search(r"\bblack\b", low):
        return "black"
    if re.search(r"\brgb\b", low):
        return "rgb"
    return None


def model_tokens(name, capacity=None, brand=None):
    low = (name or "").lower().replace("+", " plus ")
    low = re.sub(r"(?<!\d)\d+\s*x\s*\d+\s*gb\b", " ", low)
    low = re.sub(r"(?<!\d)\d+\s*gb\b", " ", low)
    low = re.sub(r"\bpc[45][-\s]*\d+\b", " ", low)
    low = re.sub(r"[^a-z0-9]+", " ", low)
    out = []
    for token in low.split():
        if brand and token == brand:
            continue
        if brand == "gskill" and token in ("g", "skill"):
            continue
        if brand == "teamgroup" and token in ("team", "group", "t", "force"):
            continue
        if brand == "siliconpower" and token in ("silicon", "power"):
            continue
        if brand == "skhynix" and token in ("sk", "hynix"):
            continue
        if token in GENERIC:
            continue
        if token.isdigit() and capacity is not None and int(token) == int(capacity):
            continue
        if len(token) < 2 and token not in ("m", "i", "x", "e") and not token.isdigit():
            continue
        out.append(token)
    return set(out)


def build_candidates(manifest_path):
    with open(manifest_path, newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    by_spec = defaultdict(list)
    for row in rows:
        name = row.get("name") or ""
        if BAD_RE.search(name):
            continue
        brand = brand_of(name)
        capacity, modules, size = kit_info(name)
        ddr = ddr_type(name)
        speed = speed_ghz(name)
        if not brand or not capacity or not ddr or not speed:
            continue
        if capacity not in CAPACITY_VALUES:
            continue
        tokens = model_tokens(name, capacity, brand)
        if not tokens:
            continue
        by_spec[(brand, ddr, capacity)].append({
            "name": name,
            "brand": brand,
            "ddr": ddr,
            "capacity": capacity,
            "speed": speed,
            "modules": modules,
            "module_size": size,
            "cas": cas_latency(name),
            "color": color_of(name),
            "tokens": tokens,
            "file": row.get("file") or "",
            "source": row.get("source") or "",
            "source_page": row.get("source_page") or "",
            "image_url": row.get("image_url") or "",
            "sha256": row.get("sha256") or "",
        })
    return by_spec


def choose_candidate(by_spec, cache_row):
    name = cache_row.get("name") or ""
    brand = brand_from_field(cache_row.get("brand"))
    ddr = cache_row.get("module_type")
    try:
        capacity = int(float(cache_row.get("capacity_gb")))
    except (TypeError, ValueError):
        return None
    if not name or not brand or not ddr or not capacity:
        return None
    try:
        speed = round(float(cache_row.get("speed_ghz")), 2)
    except (TypeError, ValueError):
        return None
    modules = cache_row.get("modules")
    module_size = cache_row.get("module_size_gb")
    cas = cache_row.get("cas_timing")
    color = str(cache_row.get("color") or "").lower()
    tokens = model_tokens(name, capacity, brand)
    if not tokens:
        return None
    viable = []
    for order, candidate in enumerate(by_spec.get((brand, ddr, capacity), [])):
        if abs(candidate["speed"] - speed) > 0.02:
            continue
        if modules and candidate["modules"] and int(modules) != candidate["modules"]:
            continue
        if module_size and candidate["module_size"] and abs(float(module_size) - candidate["module_size"]) > 0.01:
            continue
        if cas and candidate["cas"] and abs(float(cas) - candidate["cas"]) > 0.5:
            continue
        if "white" in color and candidate["color"] != "white":
            continue
        if "rgb" in color and candidate["color"] != "rgb" and candidate["color"] != "white":
            continue
        if candidate["color"] == "white" and "white" not in color:
            continue
        matched = True
        for token in tokens:
            if not any(
                token == other
                or (len(token) >= 2 and other.startswith(token) and other[len(token):].isdigit())
                for other in candidate["tokens"]
            ):
                matched = False
                break
        if not matched:
            continue
        if any(
            variant in candidate["tokens"] and variant not in tokens
            for variant in VARIANTS
        ):
            continue
        extra = len(candidate["tokens"] - tokens)
        viable.append((extra, -order, candidate))
    if not viable:
        return None
    viable.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return viable[0][2]


def load_cache(path):
    path = Path(path)
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return json.load(handle)
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def load_verified(path):
    try:
        with path.open(encoding="utf-8") as handle:
            payload = json.load(handle)
        if isinstance(payload, dict) and isinstance(payload.get("images"), dict):
            return payload
    except (OSError, ValueError):
        pass
    return {"version": 1, "images": {}}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Promote conservative memory images.")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--verified", type=Path, default=collect_images.VERIFIED_PATH)
    parser.add_argument("--static-dir", type=Path, default=collect_images.STATIC_PARTS_DIR)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args(argv)

    by_spec = build_candidates(args.manifest)
    cache = load_cache(args.cache)
    verified = load_verified(args.verified)
    existing = verified["images"]
    manifest_dir = Path(args.manifest).resolve().parent

    groups = OrderedDict()
    for row in cache.get("memory", []):
        name = (row.get("name") or "").strip()
        if not name:
            continue
        groups.setdefault(" ".join(name.lower().split()), []).append(row)

    to_add = []
    skipped_existing = 0
    skipped_no_image = 0
    for normalized, rows in groups.items():
        rows = sorted(
            rows,
            key=lambda row: (row.get("price") is None, row.get("price") or 0, row.get("name") or ""),
        )
        main = rows[0]
        name = (main.get("name") or "").strip()
        candidate = choose_candidate(by_spec, main)
        if candidate is None:
            skipped_no_image += 1
            continue
        if normalized in existing and not args.force:
            skipped_existing += 1
            continue
        to_add.append((name, candidate))

    if args.limit:
        to_add = to_add[:args.limit]

    print(f"candidate brand/DDR/capacity groups: {len(by_spec)}")
    print(f"unique cache memory names: {len(groups)}")
    print(f"matched names: {len(to_add) + skipped_existing}")
    print(f"already verified: {skipped_existing}")
    print(f"skipped without a safe image: {skipped_no_image}")
    print(f"will promote: {len(to_add)}")

    if args.dry_run:
        for name, candidate in to_add[:35]:
            print(f"  {name[:70]} <- {candidate['name'][:100]}")
        if len(to_add) > 35:
            print(f"  ... {len(to_add) - 35} more")
        return 0

    promoted = 0
    for name, candidate in to_add:
        path = Path(candidate["file"])
        if not path.is_absolute():
            path = manifest_dir / path
        collect_images.promote(
            name,
            path,
            verified_path=args.verified,
            static_dir=args.static_dir,
            source=candidate.get("source") or "Newegg",
            source_page=candidate.get("source_page") or "",
            image_url=candidate.get("image_url") or "",
        )
        promoted += 1
        if promoted % 25 == 0:
            print(f"promoted {promoted}/{len(to_add)}")
    print(f"promoted {promoted} memory images")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
