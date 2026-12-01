"""Promote conservative case images from the inbox batch.

Matches cache case names by brand, model tokens, form factor and color.
Fans, panels, risers, test benches and other accessories are ignored.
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

DEFAULT_MANIFEST = ROOT / "data" / "image_candidates" / "inbox" / "case" / "manifest.csv"
DEFAULT_CACHE = ROOT / "data" / "cache_us.json.gz"

BRAND_RULES = [
    ("lian li", "lianli"), ("fractal design", "fractal"), ("cooler master", "coolermaster"),
    ("be quiet", "bequiet"), ("in win", "inwin"), ("darkflash", "darkflash"),
    ("gamemax", "gamemax"), ("diy-pc", "diypc"), ("diy pc", "diypc"),
    ("montech", "montech"), ("phanteks", "phanteks"), ("thermaltake", "thermaltake"),
    ("corsair", "corsair"), ("nzxt", "nzxt"), ("deepcool", "deepcool"),
    ("silverstone", "silverstone"), ("antec", "antec"), ("sama", "sama"),
    ("musetex", "musetex"), ("rosewill", "rosewill"), ("bitfenix", "bitfenix"),
    ("hyte", "hyte"), ("jonsbo", "jonsbo"), ("cougar", "cougar"),
    ("aerocool", "aerocool"), ("zalman", "zalman"), ("vetroo", "vetroo"),
    ("abkoncore", "abkoncore"), ("adata", "adata"), ("xpg", "adata"),
    ("abs", "abs"), ("apevia", "apevia"), ("azza", "azza"), ("raijintek", "raijintek"),
    ("vivo", "vivo"), ("segotep", "segotep"), ("metallicgear", "metallicgear"),
]
BAD_RE = re.compile(
    r"\b(?:case\s*fan|cpu\s*cooler|radiator|fan\s*pack|fans?\s*only|"
    r"light\s*bar|strip|riser|cable|bracket|mount|stand|test\s*bench|"
    r"open\s*frame|bag|sleeve|replacement|compatible\s+with|"
    r"for\s+(?:Dell|HP|Lenovo)|server|mining|rack|accessory|accessories|"
    r"decor|decoration|ambient)\b",
    re.I,
)
VARIANTS = {"rgb", "argb", "mesh", "airflow", "flow", "lite", "xl", "evo",
            "pro", "ii", "plus", "max", "se", "wood", "curve", "frame", "rs",
            "compact", "glass", "tempered"}
GENERIC = {
    "case", "chassis", "tower", "computer", "pc", "gaming", "mid", "full",
    "micro", "atx", "matx", "itx", "eatx", "microatx", "miniitx",
    "with", "and", "the", "for", "new", "steel",
    "plastic", "wood", "wooden", "panel", "panels", "front", "side",
    "black", "white", "color", "colour", "edition", "series", "model",
    "supports", "support", "included", "fans", "fan", "type", "usb",
    "audio", "high", "mid-tower", "full-tower",
}


def brand_of(name):
    low = (name or "").lower()
    for needle, label in BRAND_RULES:
        pattern = r"\b" + re.escape(needle).replace(r"\ ", r"\s*") + r"\b"
        if re.search(pattern, low):
            return label
    return None


def brand_from_field(value):
    raw = (value or "").strip().lower().replace(" ", "")
    for needle, label in BRAND_RULES:
        if raw == needle or raw == label:
            return label
    return brand_of(value)


def form_of(name):
    low = (name or "").lower()
    if re.search(r"\b(?:e-?atx|ssi-?eeb)\b", low):
        return "EATX"
    if re.search(r"\b(?:micro\s*atx|microatx|m-?atx|matx)\b", low):
        return "MATX"
    if re.search(r"\b(?:mini\s*itx|mini-itx|itx)\b", low):
        return "ITX"
    if re.search(r"\batx\b", low):
        return "ATX"
    return None


def color_of(name):
    low = (name or "").lower()
    white = bool(re.search(r"\bwhite\b", low))
    black = bool(re.search(r"\bblack\b", low))
    if white and black:
        return "both"
    if white:
        return "white"
    if black:
        return "black"
    return None


def model_tokens(name, brand=None):
    low = (name or "").lower().replace("+", " plus ")
    low = re.sub(r"\btype[- ]?c\b", " ", low)
    low = re.sub(r"[^a-z0-9]+", " ", low)
    out = []
    for token in low.split():
        if brand and token == brand:
            continue
        if brand == "lianli" and token in ("lian", "li"):
            continue
        if brand == "coolermaster" and token in ("cooler", "master"):
            continue
        if brand == "bequiet" and token in ("be", "quiet"):
            continue
        if brand == "fractal" and token in ("fractal", "design"):
            continue
        if brand == "inwin" and token in ("in", "win"):
            continue
        if brand == "diypc" and token in ("diy", "pc"):
            continue
        if token in GENERIC:
            continue
        out.append(token)
    return set(out)


def build_candidates(manifest_path):
    with open(manifest_path, newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    by_brand = defaultdict(list)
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
        by_brand[brand].append({
            "name": name,
            "brand": brand,
            "form": form_of(name),
            "color": color_of(name),
            "tokens": tokens,
            "file": row.get("file") or "",
            "source": row.get("source") or "",
            "source_page": row.get("source_page") or "",
            "image_url": row.get("image_url") or "",
            "sha256": row.get("sha256") or "",
        })
    return by_brand


def cache_form(row):
    value = (row.get("form_factor") or "").lower()
    if "micro" in value or "matx" in value:
        return "MATX"
    if "mini" in value or "itx" in value:
        return "ITX"
    if "e-atx" in value or "eatx" in value:
        return "EATX"
    if "atx" in value:
        return "ATX"
    return None


def cache_color(row):
    value = (row.get("color") or "").lower()
    white = "white" in value
    black = "black" in value
    if white and black:
        return "both"
    if white:
        return "white"
    if black:
        return "black"
    return None


def choose_candidate(by_brand, cache_row):
    name = cache_row.get("name") or ""
    brand = brand_from_field(cache_row.get("brand"))
    if not name or not brand:
        return None
    c_form = cache_form(cache_row)
    c_color = cache_color(cache_row)
    tokens = model_tokens(name, brand)
    if not tokens:
        return None
    viable = []
    for order, candidate in enumerate(by_brand.get(brand, [])):
        if c_form and candidate["form"] and candidate["form"] != c_form:
            continue
        if c_color == "white" and candidate["color"] not in ("white", "both"):
            continue
        if c_color == "black" and candidate["color"] not in ("black", "both"):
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
        extras = candidate["tokens"] - tokens
        if any(token.isdigit() or len(token) == 1 for token in extras):
            continue
        if any(re.fullmatch(r"[a-z]\d+", token) for token in extras):
            continue
        extra = len(extras)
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
    parser = argparse.ArgumentParser(description="Promote conservative case images.")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--verified", type=Path, default=collect_images.VERIFIED_PATH)
    parser.add_argument("--static-dir", type=Path, default=collect_images.STATIC_PARTS_DIR)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args(argv)

    by_brand = build_candidates(args.manifest)
    cache = load_cache(args.cache)
    verified = load_verified(args.verified)
    existing = verified["images"]
    manifest_dir = Path(args.manifest).resolve().parent

    groups = OrderedDict()
    for row in cache.get("case", []):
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
        candidate = choose_candidate(by_brand, main)
        if candidate is None:
            skipped_no_image += 1
            continue
        if normalized in existing and not args.force:
            skipped_existing += 1
            continue
        to_add.append((name, candidate))

    if args.limit:
        to_add = to_add[:args.limit]

    print(f"candidate brands: {len(by_brand)}")
    print(f"unique cache case names: {len(groups)}")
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
    print(f"promoted {promoted} case images")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
