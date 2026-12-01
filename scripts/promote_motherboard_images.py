"""Promote conservative motherboard images from the inbox batches.

Matches cache board names by brand, socket, form factor and model tokens.
Server/refurbished and bundle listings are ignored. One image is promoted per
cache part name.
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
    ROOT / "data" / "image_candidates" / "inbox" / "motherboard" / "manifest.csv",
    ROOT / "data" / "image_candidates" / "inbox" / "motherboard-2" / "manifest.csv",
]
DEFAULT_CACHE = ROOT / "data" / "cache_us.json.gz"

BRAND_RULES = [
    ("asrock", "asrock"), ("asus", "asus"), ("msi", "msi"),
    ("gigabyte", "gigabyte"), ("biostar", "biostar"), ("evga", "evga"),
    ("nzxt", "nzxt"), ("supermicro", "supermicro"), ("intel", "intel"),
    ("amd", "amd"), ("foxconn", "foxconn"), ("ecs", "ecs"),
    ("colorful", "colorful"), ("maxsun", "maxsun"), ("yeston", "yeston"),
]
BAD_RE = re.compile(
    r"\b(?:refurbished|used|open\s*box|renewed|laptop|notebook|mini\s*pc|"
    r"prebuilt|bundle|combo|server|workstation|dual\s*socket|for\s+parts|"
    r"replacement|compatible)\b",
    re.I,
)
VARIANTS = {"wifi", "ax", "ac", "bt", "ii", "pro", "plus", "max", "se", "lite"}
GENERIC = {
    "motherboard", "mainboard", "board", "amd", "intel", "am4", "am5", "am3",
    "am3+", "lga", "1200", "1151", "1150", "1155", "1700", "1851", "2011",
    "2066", "ddr3", "ddr4", "ddr5", "atx", "micro", "mini", "itx", "matx",
    "eatx", "socket", "chipset", "with", "and", "the", "for", "new",
    "dual", "channel", "pcie", "m2", "sata", "usb", "type", "c", "hdmi",
    "displayport", "gbe", "lan", "wifi", "bluetooth", "audio", "rgb",
    "gaming", "series", "edition", "model", "r2", "r3", "r4", "r5", "rev",
    "v2", "v3", "v", "gen", "generation", "support", "supports", "ready",
}


def brand_of(name):
    low = (name or "").lower()
    for needle, label in BRAND_RULES:
        if re.search(r"\b" + re.escape(needle) + r"\b", low):
            return label
    return None


def brand_from_field(value):
    raw = (value or "").strip().lower().replace(" ", "")
    for needle, label in BRAND_RULES:
        if raw == needle or raw == label:
            return label
    return brand_of(value)


def socket_of(name):
    match = re.search(r"\b(AM[345]\+?|LGA\s*\d{3,4}|sTR[45]|TR4)\b", name or "", re.I)
    if not match:
        return None
    return re.sub(r"\s+", "", match.group(1)).upper()


def form_of(name):
    low = (name or "").lower()
    if re.search(r"\be-?atx\b", low):
        return "EATX"
    if re.search(r"\b(micro\s*atx|matx|m-atx)\b", low):
        return "MATX"
    if re.search(r"\b(mini\s*itx|itx)\b", low):
        return "ITX"
    if re.search(r"\batx\b", low):
        return "ATX"
    return None


def model_tokens(name, brand=None):
    low = (name or "").lower().replace("+", " plus ")
    low = re.sub(r"\b(?:r|rev|v)\s*\d+(?:\.\d+)?\b", " ", low)
    low = re.sub(r"[^a-z0-9]+", " ", low)
    out = []
    for token in low.split():
        if brand and token == brand:
            continue
        if token in GENERIC:
            continue
        out.append(token)
    return set(out)


def build_candidates(manifest_paths):
    by_socket = defaultdict(list)
    for manifest_path in manifest_paths:
        with open(manifest_path, newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        for row in rows:
            name = row.get("name") or ""
            if BAD_RE.search(name):
                continue
            brand = brand_of(name)
            if not brand:
                continue
            tokens = model_tokens(name, brand)
            if not tokens:
                continue
            by_socket[(brand, socket_of(name))].append({
                "name": name,
                "brand": brand,
                "socket": socket_of(name),
                "form": form_of(name),
                "tokens": tokens,
                "file": row.get("file") or "",
                "source": row.get("source") or "",
                "source_page": row.get("source_page") or "",
                "image_url": row.get("image_url") or "",
                "sha256": row.get("sha256") or "",
            })
    return by_socket


def cache_socket(row):
    value = (row.get("socket") or "").upper().replace(" ", "")
    return value or None


def cache_form(row):
    value = (row.get("form_factor") or "").lower()
    if "micro" in value:
        return "MATX"
    if "mini" in value or "itx" in value:
        return "ITX"
    if "e-atx" in value or "eatx" in value:
        return "EATX"
    if "atx" in value:
        return "ATX"
    return None


def choose_candidate(by_socket, cache_row):
    name = cache_row.get("name") or ""
    brand = brand_from_field(cache_row.get("brand"))
    if not name or not brand:
        return None
    c_socket = cache_socket(cache_row)
    c_form = cache_form(cache_row)
    tokens = model_tokens(name, brand)
    if not tokens:
        return None
    viable = []
    for order, candidate in enumerate(by_socket.get((brand, c_socket), [])):
        if c_form and candidate["form"] and candidate["form"] != c_form:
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
    parser = argparse.ArgumentParser(description="Promote conservative motherboard images.")
    parser.add_argument("--manifest", type=Path, action="append", default=None)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--verified", type=Path, default=collect_images.VERIFIED_PATH)
    parser.add_argument("--static-dir", type=Path, default=collect_images.STATIC_PARTS_DIR)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args(argv)

    manifests = args.manifest or DEFAULT_MANIFESTS
    by_socket = build_candidates(manifests)
    cache = load_cache(args.cache)
    verified = load_verified(args.verified)
    existing = verified["images"]
    manifest_dirs = [Path(path).resolve().parent for path in manifests]

    groups = OrderedDict()
    for row in cache.get("motherboard", []):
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
        candidate = choose_candidate(by_socket, main)
        if candidate is None:
            skipped_no_image += 1
            continue
        if normalized in existing and not args.force:
            skipped_existing += 1
            continue
        to_add.append((name, candidate))

    if args.limit:
        to_add = to_add[:args.limit]

    print(f"candidate brand/socket groups: {len(by_socket)}")
    print(f"unique cache motherboard names: {len(groups)}")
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
    print(f"promoted {promoted} motherboard images")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
