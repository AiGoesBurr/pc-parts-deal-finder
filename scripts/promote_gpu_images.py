"""Promote high-confidence GPU images from the one-click batch.

The GPU cache is chipset-level (for example "GeForce RTX 5080"), while Newegg
listings are AIB-specific. This script matches by strict chipset suffix
(Ti/Super/XT/XTX), memory size and a unique image, prefers Founders/Reference
photos, and skips shared or variant-ambiguous images.
"""
import argparse
import csv
import gzip
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import collect_images  # noqa: E402

DEFAULT_MANIFEST = ROOT / "data" / "image_candidates" / "oneclick" / "manifest.csv"
DEFAULT_CACHE = ROOT / "data" / "cache_us.json.gz"

BAD_RE = re.compile(
    r"\b(?:laptop|notebook|mobile|max-q|egpu|external|water\s*block|waterblock|waterforce|"
    r"liquid\s*cooled|hybrid\s*cooling|wb|embedded|oem|anniversary|50th|le|"
    r"backplate|support\s*bracket|gpu\s*support|vertical\s*mount|riser|adapter|"
    r"cable|dock|enclosure|bundle|combo|prebuilt|pre-built|desktop\s*pc|"
    r"workstation\s*pc|server|tesla|quadro|firepro|grid|"
    r"rx\s*\d{3,4}\s*[ms]|rtx\s*\d{3,4}\s*[ms]|gtx\s*\d{3,4}\s*[ms]|\d{4}e)\b",
    re.I,
)
CACHE_SKIP_RE = re.compile(
    r"\b(?:laptop|notebook|mobile|embedded|oem|anniversary|50th|le)\b|"
    r"\b(?:rx|rtx|gtx)\s*\d{3,4}\s*[ms]\b|\b\d{4}e\b",
    re.I,
)
REF_RE = re.compile(r"\b(?:founders?\s*edition|reference|fe)\b", re.I)
REFURB_RE = re.compile(r"\brefurbished\b|\bused\b|\bopen\s*box\b|\brenewed\b", re.I)
SPECIAL_RE = re.compile(r"\b(?:white|noctua|pink|sakura|frieren|warcraft|anniversary|waifu|waterforce)\b", re.I)
KNOWN_RE = re.compile(
    r"\b(?:ASUS|MSI|GIGABYTE|EVGA|ZOTAC|SAPPHIRE|XFX|POWERCOLOR|ASROCK|PNY|"
    r"NVIDIA|AMD|INTEL)\b",
    re.I,
)
REFERENCE_BRAND_RE = re.compile(r"^\s*(?:NVIDIA|AMD|INTEL)\b", re.I)
OBSCURE_RE = re.compile(r"\b(?:SongryVGA|SRhonyra|Yeston|Maxsun|Gunnir|Dataland|PHDGD)\b", re.I)


def gpu_variant_key(name):
    text = (name or "").lower()
    if BAD_RE.search(text):
        return None
    match = re.search(r"\b(rtx|gtx)\s*(\d{4})\s*(ti\s*super|ti|super)?", text)
    if match:
        key = f"{match.group(1)}{match.group(2)}"
        suffix = (match.group(3) or "").replace(" ", "")
        if suffix:
            key += suffix
        if match.group(2) in ("4090", "5090"):
            if re.search(rf"\b{match.group(2)}\s*d\s*v2\b", text):
                key += "dv2"
            elif re.search(rf"\b{match.group(2)}\s*d\b", text):
                key += "d"
        return key
    match = re.search(r"\brx\s*(\d{4})\s*(xtx|xt|gre)?", text)
    if match:
        key = f"rx{match.group(1)}"
        if match.group(2):
            key += match.group(2)
        return key
    match = re.search(r"\barc\s*([ab]\d{3})\b", text)
    if match:
        return f"arc{match.group(1)}"
    return None


def memory_gb(name):
    text = (name or "").lower()
    match = re.search(r"\b(\d{1,2})\s*gb\b", text)
    if match:
        return int(match.group(1))
    match = re.search(r"\b(\d{1,2})g\b", text)
    return int(match.group(1)) if match else None


def candidate_score(name):
    if BAD_RE.search(name):
        return None
    score = 0
    if REF_RE.search(name):
        score += 5
    if KNOWN_RE.search(name):
        score += 2
    if REFERENCE_BRAND_RE.search(name):
        score += 1
    if OBSCURE_RE.search(name):
        score -= 2
    if REFURB_RE.search(name):
        score -= 4
    if SPECIAL_RE.search(name):
        score -= 1
    return score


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


def build_candidates(manifest_path):
    with open(manifest_path, newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    by_key = defaultdict(list)
    hash_keys = defaultdict(set)
    for row in rows:
        key = gpu_variant_key(row.get("name") or "")
        if not key:
            continue
        score = candidate_score(row.get("name") or "")
        if score is None:
            continue
        row["_score"] = score
        row["_memory"] = memory_gb(row.get("name") or "")
        by_key[key].append(row)
        hash_keys[row["sha256"]].add(key)
    return by_key, hash_keys


def choose_candidate(by_key, hash_keys, key, required_memory):
    viable = []
    for order, row in enumerate(by_key.get(key, [])):
        if required_memory is not None and row["_memory"] != required_memory:
            continue
        viable.append((row["_score"], -order, row))
    if not viable:
        return None
    viable.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for _, _, row in viable:
        # A photo reused by a different chip is generic, not a verified match.
        if len(hash_keys[row["sha256"]]) == 1:
            return row
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description="Promote exact-chipset GPU images.")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--verified", type=Path, default=collect_images.VERIFIED_PATH)
    parser.add_argument("--static-dir", type=Path, default=collect_images.STATIC_PARTS_DIR)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args(argv)

    by_key, hash_keys = build_candidates(args.manifest)
    cache = load_cache(args.cache)
    verified = load_verified(args.verified)
    existing = verified["images"]
    manifest_dir = Path(args.manifest).resolve().parent

    cache_by_key = defaultdict(list)
    for row in cache.get("gpus", []):
        key = gpu_variant_key(row.get("name") or "")
        if key:
            cache_by_key[key].append(row)

    to_add = []
    skipped_existing = 0
    skipped_no_image = 0
    for key, cache_rows in cache_by_key.items():
        if key not in by_key:
            continue
        for cache_row in cache_rows:
            name = (cache_row.get("name") or "").strip()
            if not name or CACHE_SKIP_RE.search(name):
                continue
            required_memory = memory_gb(name)
            candidate = choose_candidate(by_key, hash_keys, key, required_memory)
            if candidate is None:
                skipped_no_image += 1
                continue
            normalized = " ".join(name.lower().split())
            if normalized in existing and not args.force:
                skipped_existing += 1
                continue
            to_add.append((name, candidate, key))

    if args.limit:
        to_add = to_add[:args.limit]

    print(f"candidate keys: {len(by_key)}")
    print(f"cache GPU keys: {len(cache_by_key)}")
    print(f"matched cache rows: {len(to_add) + skipped_existing}")
    print(f"already verified: {skipped_existing}")
    print(f"skipped without a safe image: {skipped_no_image}")
    print(f"will promote: {len(to_add)}")

    if args.dry_run:
        for name, candidate, key in to_add[:30]:
            print(f"  [{key}] {name} <- {candidate['file']}")
        if len(to_add) > 30:
            print(f"  ... {len(to_add) - 30} more")
        return 0

    promoted = 0
    for name, candidate, key in to_add:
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
        if promoted % 50 == 0:
            print(f"promoted {promoted}/{len(to_add)}")
    print(f"promoted {promoted} GPU images")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
