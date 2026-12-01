"""Promote conservative storage images from the inbox batches.

Matches consumer SSD/HDD cache rows by brand, model tokens, capacity, storage
type, interface and form factor. Server/SAS and refurbished listings are
ignored. One image is promoted per cache part name.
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

DEFAULT_MANIFESTS = [
    ROOT / "data" / "image_candidates" / "inbox" / "storage" / "manifest.csv",
    ROOT / "data" / "image_candidates" / "inbox" / "storage-2" / "manifest.csv",
]
DEFAULT_CACHE = ROOT / "data" / "cache_us.json.gz"

BRAND_RULES = [
    ("western digital", "westerndigital"), ("wd_black", "westerndigital"),
    ("wd blue", "westerndigital"), ("wd black", "westerndigital"),
    ("wd red", "westerndigital"), ("wd purple", "westerndigital"),
    ("wd green", "westerndigital"), ("wd", "westerndigital"),
    ("seagate", "seagate"), ("samsung", "samsung"), ("crucial", "crucial"),
    ("kingston", "kingston"), ("sk hynix", "skhynix"), ("hynix", "skhynix"),
    ("solidigm", "solidigm"), ("sabrent", "sabrent"), ("corsair", "corsair"),
    ("adata", "adata"), ("xpg", "adata"), ("team group", "teamgroup"),
    ("teamgroup", "teamgroup"), ("t-force", "teamgroup"), ("lexar", "lexar"),
    ("silicon power", "siliconpower"), ("sandisk", "sandisk"),
    ("toshiba", "toshiba"), ("hgst", "hgst"), ("intel", "intel"),
    ("micron", "micron"), ("plextor", "plextor"), ("mushkin", "mushkin"),
    ("patriot", "patriot"), ("pny", "pny"), ("netac", "netac"),
    ("fanxiang", "fanxiang"), ("acer", "acer"), ("agi", "agi"),
    ("apacer", "apacer"), ("transcend", "transcend"), ("verbatim", "verbatim"),
]
BAD_RE = re.compile(
    r"\b(?:SAS|IDE|PATA|Ultra\s*ATA|ATA-?\d|enterprise|server|Dell|Lenovo|HP|HPE|"
    r"PowerEdge|EQL|Savvio|0[- ]?hours?|0[- ]?hrs?|refurbished|used|open\s*box|"
    r"renewed|caddy|not\s+for\s+home|replacement|compatible|external|portable|"
    r"enclosure|adapter|dock|USB|Thunderbolt|pack|pcs?|pieces?)\b",
    re.I,
)
CACHE_SKIP_RE = re.compile(
    r"\b(?:SAS|PATA|U\.2|enterprise|server|Dell|Lenovo|HP|HPE|refurbished|"
    r"used|replacement|compatible)\b",
    re.I,
)
VARIANTS = {"pro", "plus", "evo", "qvo", "max", "heatsink", "lite", "se"}
GENERIC = {
    "ssd", "hdd", "nvme", "sata", "pcie", "gen", "m2", "m", "2280", "2230",
    "2242", "2260", "22110", "internal", "solid", "state", "drive", "drives",
    "hard", "disk", "inch", "2", "5", "3", "with", "for", "and", "the",
    "read", "write", "mb", "s", "gb", "tb", "up", "to", "3d", "nand", "tlc",
    "qlc", "cache", "rpm", "desktop", "laptop", "notebook", "gaming", "pc",
    "computer", "new", "latest", "series", "model", "pack", "kit", "internal",
    "form", "factor", "interface", "speed", "sequential", "up", "to",
}
CAPACITY_VALUES = {
    32, 40, 60, 64, 80, 120, 128, 240, 250, 256, 320, 400, 480, 500, 512,
    640, 750, 800, 960, 1000, 1024, 1200, 1280, 1500, 1600, 1920, 2000,
    2048, 3000, 4000, 4096, 6000, 8000, 8192,
}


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


def capacity_gb(name):
    text = name or ""
    match = re.search(r"(?<!\d)(\d+(?:\.\d+)?)\s*(TB|GB)\b", text, re.I)
    if match:
        value = float(match.group(1))
        return round(value * 1000 if match.group(2).lower() == "tb" else value, 2)
    return None


def storage_type(name, default=None):
    low = (name or "").lower()
    if re.search(r"\bssd\b|solid\s*state|nvme", low):
        return "SSD"
    if re.search(r"\bhdd\b|hard\s*drive|hard\s*disk", low):
        return "HDD"
    return default


def interface_type(name):
    low = (name or "").lower()
    if re.search(r"\bnvme\b|pcie|m\.?2", low):
        return "M2"
    if re.search(r"\bsata\b", low):
        return "SATA"
    if re.search(r"\bmsata\b", low):
        return "mSATA"
    return None


def form_type(name):
    low = (name or "").lower()
    match = re.search(r"m\.?2[- ]?(?:2280|2230|2242|2260|22110)", low)
    if match:
        return "M2-" + match.group(0)[-4:]
    if re.search(r"\bm\.?2\b", low):
        return "M2"
    if re.search(r"3\.5", low):
        return "3.5"
    if re.search(r"2\.5", low):
        return "2.5"
    if re.search(r"\bmsata\b", low):
        return "mSATA"
    return None


def model_tokens(name, capacity=None, brand=None):
    low = (name or "").lower().replace("+", " plus ")
    low = re.sub(r"(?<!\d)\d+(?:\.\d+)?\s*(?:tb|gb)\b", " ", low)
    low = re.sub(r"[^a-z0-9]+", " ", low)
    out = []
    for token in low.split():
        if brand and token == brand:
            continue
        if brand == "westerndigital" and token in ("western", "digital", "wd"):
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
        if len(token) < 2 and token not in ("m", "i", "x", "e"):
            continue
        out.append(token)
    return set(out)


def build_candidates(manifest_paths):
    by_brand_capacity = defaultdict(list)
    for manifest_path in manifest_paths:
        default_type = "SSD" if "storage-2" in str(manifest_path) else "HDD"
        with open(manifest_path, newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        for row in rows:
            name = row.get("name") or ""
            if BAD_RE.search(name):
                continue
            brand = brand_of(name)
            capacity = capacity_gb(name)
            kind = storage_type(name, default_type)
            if not brand or not capacity or not kind:
                continue
            tokens = model_tokens(name, capacity, brand)
            if not tokens:
                continue
            by_brand_capacity[(brand, capacity, kind)].append({
                "name": name,
                "brand": brand,
                "capacity": capacity,
                "type": kind,
                "interface": interface_type(name),
                "form": form_type(name),
                "tokens": tokens,
                "file": row.get("file") or "",
                "source": row.get("source") or "",
                "source_page": row.get("source_page") or "",
                "image_url": row.get("image_url") or "",
                "sha256": row.get("sha256") or "",
            })
    return by_brand_capacity


def cache_interface(row):
    interface = (row.get("interface") or "").lower()
    if "m.2" in interface or "pcie" in interface:
        return "M2"
    if "msata" in interface:
        return "mSATA"
    if "sata" in interface:
        return "SATA"
    return None


def cache_form(row):
    form = (row.get("form_factor") or "").lower()
    if "m.2" in form:
        match = re.search(r"m\.2-(\d{4})", form)
        return "M2-" + match.group(1) if match else "M2"
    if "3.5" in form:
        return "3.5"
    if "2.5" in form:
        return "2.5"
    if "msata" in form:
        return "mSATA"
    return None


def compatible_form(cache, candidate):
    if not cache or not candidate:
        return True
    if cache.startswith("M2"):
        if not candidate.startswith("M2"):
            return False
        if "-" in cache and "-" in candidate:
            return cache == candidate
        return True
    return cache == candidate


def choose_candidate(by_brand_capacity, cache_row):
    name = cache_row.get("name") or ""
    brand = brand_from_field(cache_row.get("brand"))
    try:
        capacity = float(cache_row.get("capacity_gb"))
    except (TypeError, ValueError):
        return None
    kind = "SSD" if cache_row.get("storage_type") == "SSD" else "HDD"
    if not name or not brand or not capacity:
        return None
    tokens = model_tokens(name, capacity, brand)
    if not tokens:
        return None
    c_interface = cache_interface(cache_row)
    c_form = cache_form(cache_row)
    viable = []
    for order, candidate in enumerate(by_brand_capacity.get((brand, capacity, kind), [])):
        if c_interface and candidate["interface"] and candidate["interface"] != c_interface:
            continue
        if c_form and candidate["form"] and not compatible_form(c_form, candidate["form"]):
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
    parser = argparse.ArgumentParser(description="Promote conservative storage images.")
    parser.add_argument("--manifest", type=Path, action="append", default=None)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--verified", type=Path, default=collect_images.VERIFIED_PATH)
    parser.add_argument("--static-dir", type=Path, default=collect_images.STATIC_PARTS_DIR)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args(argv)

    manifests = args.manifest or DEFAULT_MANIFESTS
    by_brand_capacity = build_candidates(manifests)
    cache = load_cache(args.cache)
    verified = load_verified(args.verified)
    existing = verified["images"]
    manifest_dirs = [Path(path).resolve().parent for path in manifests]

    groups = OrderedDict()
    for row in cache.get("storage", []):
        name = (row.get("name") or "").strip()
        if not name or CACHE_SKIP_RE.search(name):
            continue
        interface = (row.get("interface") or "").lower()
        if "sas" in interface or "pata" in interface or "u.2" in interface:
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
        candidate = choose_candidate(by_brand_capacity, main)
        if candidate is None:
            skipped_no_image += 1
            continue
        if normalized in existing and not args.force:
            skipped_existing += 1
            continue
        to_add.append((name, candidate))

    if args.limit:
        to_add = to_add[:args.limit]

    print(f"candidate brand/capacity/type groups: {len(by_brand_capacity)}")
    print(f"unique cache storage names: {len(groups)}")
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
            # Candidate files are relative to the manifest's category folder.
            for folder in manifest_dirs:
                possible = folder / path
                if possible.exists():
                    path = possible
                    break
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
    print(f"promoted {promoted} storage images")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
