"""Promote conservative PSU images from the inbox batch.

Matches cache PSU names to Newegg listings by brand, wattage, efficiency,
modularity, form factor and model tokens. Cache names repeat across wattages,
so only one image is promoted per part name (the variant shown as the page's
main row).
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

DEFAULT_MANIFEST = ROOT / "data" / "image_candidates" / "inbox" / "psu" / "manifest.csv"
DEFAULT_CACHE = ROOT / "data" / "cache_us.json.gz"

BRAND_RULES = [
    ("be quiet", "bequiet"), ("bequiet", "bequiet"),
    ("cooler master", "coolermaster"), ("coolermaster", "coolermaster"),
    ("fsp group", "fsp"), ("fsp", "fsp"),
    ("seasonic", "seasonic"), ("sea sonic", "seasonic"),
    ("silverstone", "silverstone"), ("silver stone", "silverstone"),
    ("adata", "adata"), ("xpg", "adata"),
    ("super flower", "superflower"), ("lian li", "lianli"),
    ("gigabyte", "gigabyte"), ("asrock", "asrock"), ("asus", "asus"),
    ("msi", "msi"), ("evga", "evga"), ("corsair", "corsair"),
    ("thermaltake", "thermaltake"), ("antec", "antec"), ("nzxt", "nzxt"),
    ("montech", "montech"), ("deepcool", "deepcool"), ("phanteks", "phanteks"),
    ("enermax", "enermax"), ("cougar", "cougar"), ("xfx", "xfx"),
    ("rosewill", "rosewill"), ("apevia", "apevia"), ("abs", "abs"),
    ("sama", "sama"), ("segotep", "segotep"), ("gamemax", "gamemax"),
    ("bitfenix", "bitfenix"), ("fractal", "fractal"), ("in win", "inwin"),
    ("chieftec", "chieftec"), ("zalman", "zalman"), ("raidmax", "raidmax"),
    ("aerocool", "aerocool"), ("kolink", "kolink"), ("sharkoon", "sharkoon"),
    ("lc-power", "lcpower"), ("inter-tech", "intertech"), ("raptor", "raptor"),
    ("great wall", "greatwall"), ("huntkey", "huntkey"),
    ("combat", "combat"), ("powerman", "powerman"),
]

BAD_RE = re.compile(
    r"for\s+(?:Dell|HP|Lenovo|Optiplex|ThinkCentre|ThinkStation|Precision|XPS|"
    r"Inspiron|PowerEdge)|replacement|compatible|AC\s*to\s*DC|DC\s*to\s*DC|"
    r"LED|CCTV|arcade|breadboard|voltage\s*regulator|transformer|converter|"
    r"mining|bitcoin|ethereum|proprietary|hot\s*swap|redundant|open\s*frame|"
    r"DIN\s*rail|\b1U\b|\b2U\b|\bserver\b|SFF|flex\s*atx|12V|24V|5V|19V|"
    r"adapter|charger|UPS|battery|international\s*version|no\s*warranty",
    re.I,
)
REFURB_RE = re.compile(r"\brefurbished\b|\bused\b|\bopen\s*box\b|\brenewed\b", re.I)
CACHE_SKIP_RE = re.compile(
    r"\b(?:server|redundant|hot\s*swap|mining|adapter|external|pico|open\s*frame|"
    r"1U|2U|for\s+Dell|for\s+HP|Optiplex|ThinkCentre|replacement|compatible|"
    r"oem|240v)\b",
    re.I,
)
VARIANTS = {"shift", "ii", "iii", "iv", "gh"}
COLOR_VARIANTS = {"white", "ice", "aura", "noctua", "snow", "pink", "sakura"}
COMMON_WATTS = {
    400, 430, 450, 500, 550, 600, 610, 620, 650, 700, 750, 800, 850, 900,
    1000, 1050, 1100, 1200, 1300, 1350, 1500, 1600, 1800, 2000,
}
GENERIC = {
    "power", "supply", "psu", "unit", "80", "gold", "platinum", "titanium",
    "bronze", "silver", "certified", "full", "fully", "semi", "modular", "non",
    "atx", "sfx", "tfx", "itx", "form", "factor", "pcie", "gen", "generation",
    "version", "v", "rev", "series", "edition", "rgb", "quiet", "fan", "low",
    "noise", "silent", "db", "dba", "mm", "cm", "pin", "connector",
    "connectors", "cable", "cables", "bracket", "included", "support", "ready",
    "compliant", "digital", "control", "mode", "eco", "test", "tester", "free",
    "on", "self", "size", "compact", "range", "voltage", "input", "ac", "dc",
    "max", "load", "peak", "active", "pfc", "single", "rail", "rails",
    "output", "cybenetics", "lambda", "a", "rohs", "compliance", "warranty",
    "year", "years", "shipping", "days", "with", "and", "the", "for", "new",
    "open", "box", "used", "refurbished", "international", "no", "watt",
    "watts", "w",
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


def wattage(name):
    match = re.search(r"(?<!\d)(\d{3,4})\s*(?:W|Watt|Watts)\b", name or "", re.I)
    return int(match.group(1)) if match else None


def efficiency(name):
    low = (name or "").lower()
    for tier in ("titanium", "platinum", "gold", "silver", "bronze"):
        if re.search(r"\b" + tier + r"\b", low):
            return tier
    return None


def modularity(name):
    low = (name or "").lower()
    if re.search(r"\bnon[- ]?modular\b", low):
        return "No"
    if re.search(r"\bsemi[- ]?modular\b", low):
        return "Semi"
    if re.search(r"\bfull(?:y)?[- ]?modular\b", low):
        return "Full"
    return None


def form_factor(name):
    low = (name or "").lower()
    if re.search(r"\bsfx\b", low):
        return "SFX"
    if re.search(r"\btfx\b", low):
        return "TFX"
    if re.search(r"\bflex\b", low):
        return "Flex"
    if re.search(r"\batx\b", low):
        return "ATX"
    return None


def wattage_consistent(name, value):
    if not value:
        return False
    numbers = {int(x) for x in re.findall(r"(?<!\d)(\d{3,4})(?!\d)", name or "")}
    found = {n for n in numbers if n in COMMON_WATTS}
    return not found or found == {value}


def model_tokens(name, watt=None, brand=None):
    low = (name or "").lower().replace("+", " plus ")
    low = re.sub(r"\b80\s*(?:\+|plus)\b", " ", low)
    low = re.sub(r"[^a-z0-9]+", " ", low)
    out = []
    for token in low.split():
        if brand and token == brand:
            continue
        if brand == "bequiet" and token in ("be", "quiet"):
            continue
        if brand == "coolermaster" and token in ("cooler", "master"):
            continue
        if brand == "fsp" and token == "group":
            continue
        if brand == "superflower" and token in ("super", "flower"):
            continue
        if brand == "lianli" and token in ("lian", "li"):
            continue
        if brand == "inwin" and token in ("in", "win"):
            continue
        if token in GENERIC:
            continue
        if token.isdigit():
            if watt is not None and int(token) == watt:
                continue
            if int(token) in (80, 3, 5, 0, 1):
                continue
        if len(token) < 2 and token not in ("m", "i", "x", "e", "g"):
            continue
        out.append(token)
    return set(out)


def build_candidates(manifest_path):
    with open(manifest_path, newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    by_brand_watt = defaultdict(list)
    for row in rows:
        name = row.get("name") or ""
        if BAD_RE.search(name):
            continue
        brand = brand_of(name)
        watts = wattage(name)
        if not brand or not watts or watts < 400 or watts > 2200:
            continue
        if not wattage_consistent(name, watts):
            continue
        tokens = model_tokens(name, watts, brand)
        if not tokens:
            continue
        by_brand_watt[(brand, watts)].append({
            "name": name,
            "brand": brand,
            "watt": watts,
            "eff": efficiency(name),
            "mod": modularity(name),
            "form": form_factor(name),
            "tokens": tokens,
            "refurb": bool(REFURB_RE.search(name)),
            "file": row.get("file") or "",
            "source": row.get("source") or "",
            "source_page": row.get("source_page") or "",
            "image_url": row.get("image_url") or "",
            "sha256": row.get("sha256") or "",
        })
    return by_brand_watt


def choose_candidate(by_brand_watt, cache_row):
    name = cache_row.get("name") or ""
    brand = brand_from_field(cache_row.get("brand"))
    try:
        watts = int(cache_row.get("wattage"))
    except (TypeError, ValueError):
        return None
    if not name or not brand or not watts or watts < 400:
        return None
    cache_tokens = model_tokens(name, watts, brand)
    if not cache_tokens:
        return None
    tier = efficiency(cache_row.get("efficiency") or "")
    form = (cache_row.get("form_factor") or "").upper()
    modular = cache_row.get("modular") or ""
    viable = []
    for order, candidate in enumerate(by_brand_watt.get((brand, watts), [])):
        if candidate["refurb"] and not REFURB_RE.search(name):
            continue
        if tier and candidate["eff"] and candidate["eff"] != tier:
            continue
        if form and candidate["form"] and candidate["form"] != form:
            continue
        if modular in ("Full", "Semi", "No") and candidate["mod"] and candidate["mod"] != modular:
            continue
        matched = True
        for token in cache_tokens:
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
            variant in candidate["tokens"] and variant not in cache_tokens
            for variant in VARIANTS | COLOR_VARIANTS
        ):
            continue
        extra = len(candidate["tokens"] - cache_tokens)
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
    parser = argparse.ArgumentParser(description="Promote conservative PSU images.")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--verified", type=Path, default=collect_images.VERIFIED_PATH)
    parser.add_argument("--static-dir", type=Path, default=collect_images.STATIC_PARTS_DIR)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args(argv)

    by_brand_watt = build_candidates(args.manifest)
    cache = load_cache(args.cache)
    verified = load_verified(args.verified)
    existing = verified["images"]
    manifest_dir = Path(args.manifest).resolve().parent

    groups = OrderedDict()
    for row in cache.get("psu", []):
        name = (row.get("name") or "").strip()
        if not name or CACHE_SKIP_RE.search(name):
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
        candidate = choose_candidate(by_brand_watt, main)
        if candidate is None:
            skipped_no_image += 1
            continue
        if normalized in existing and not args.force:
            skipped_existing += 1
            continue
        to_add.append((name, candidate))

    if args.limit:
        to_add = to_add[:args.limit]

    print(f"candidate brand/wattage groups: {len(by_brand_watt)}")
    print(f"unique cache PSU names: {len(groups)}")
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
    print(f"promoted {promoted} PSU images")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
