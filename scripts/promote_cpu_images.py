"""Promote high-confidence CPU images from the inbox CPU batch.

Matches Newegg CPU listings to cache CPU names by exact model key, rejects
bundles/laptops/accessories, and promotes one reviewed candidate per model.
"""
import argparse
import csv
import gzip
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ranking import cpu_model_key  # noqa: E402
from scripts import collect_images  # noqa: E402

DEFAULT_MANIFEST = ROOT / "data" / "image_candidates" / "inbox" / "cpu" / "manifest.csv"
DEFAULT_CACHE = ROOT / "data" / "cache_us.json.gz"

BAD_RE = re.compile(
    r"\b(?:bundle|combo|motherboard|mainboard|laptop|notebook|mobile|mini\s*pc|"
    r"prebuilt|pre-built|desktop\s*pc|workstation|server|case|"
    r"power\s*supply|psu|cuk)\b",
    re.I,
)
ACCESSORY_RE = re.compile(r"\b(?:cpu\s+cooler|heatsink|case\s+fan|cooling\s+fan)\b", re.I)
REFURB_RE = re.compile(r"\brefurbished\b|\bused\b|\bopen\s*box\b|\brenewed\b", re.I)
BOXED_RE = re.compile(r"\bboxed\b|\bretail\b|\bWOF\b|\bBX\d|\b100-\d", re.I)
OEM_RE = re.compile(r"\bOEM\b|\btray\b", re.I)
COOLER_RE = re.compile(r"\bwith\s+(?:wraith|stock|cpu)?\s*cooler\b", re.I)


def load_cache(path):
    path = Path(path)
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return json.load(handle)
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def load_verified(path):
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
        if isinstance(payload, dict) and isinstance(payload.get("images"), dict):
            return payload
    except (OSError, ValueError):
        pass
    return {"version": 1, "images": {}}


def candidate_score(name):
    if BAD_RE.search(name) or ACCESSORY_RE.search(name):
        return None
    score = 0
    if REFURB_RE.search(name):
        score -= 3
    if BOXED_RE.search(name):
        score += 2
    if OEM_RE.search(name):
        score -= 1
    if COOLER_RE.search(name):
        score -= 1
    return score


def choose_candidates(manifest_path):
    with open(manifest_path, newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    by_key = defaultdict(list)
    for row in rows:
        key = cpu_model_key(row.get("name") or "")
        if key:
            by_key[key].append(row)
    viable_by_key = {}
    hash_keys = defaultdict(set)
    for key, candidates in by_key.items():
        viable = []
        for order, row in enumerate(candidates):
            score = candidate_score(row.get("name") or "")
            if score is not None:
                viable.append((score, -order, row))
                hash_keys[row["sha256"]].add(key)
        if viable:
            viable.sort(key=lambda item: (item[0], item[1]), reverse=True)
            viable_by_key[key] = viable

    chosen = {}
    for key, viable in viable_by_key.items():
        # A generic photo reused by a different model is not trustworthy.
        unique = [item for item in viable if len(hash_keys[item[2]["sha256"]]) == 1]
        if unique:
            chosen[key] = unique[0][2]
    return chosen, by_key, len(viable_by_key) - len(chosen)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Promote exact-match CPU images from the inbox batch.")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--verified", type=Path, default=collect_images.VERIFIED_PATH)
    parser.add_argument("--static-dir", type=Path, default=collect_images.STATIC_PARTS_DIR)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args(argv)

    chosen, by_key, shared_only = choose_candidates(args.manifest)
    cache = load_cache(args.cache)
    verified = load_verified(args.verified)
    existing = verified["images"]

    cache_by_key = defaultdict(list)
    for row in cache.get("cpus", []):
        key = cpu_model_key(row.get("name") or "")
        if key:
            cache_by_key[key].append(row)

    overlap = [key for key in chosen if key in cache_by_key]
    to_add = []
    skipped = 0
    for key in overlap:
        candidate = chosen[key]
        for row in cache_by_key[key]:
            name = (row.get("name") or "").strip()
            normalized = " ".join(name.lower().split())
            if not name:
                continue
            if normalized in existing and not args.force:
                skipped += 1
                continue
            to_add.append((name, candidate))
    if args.limit:
        to_add = to_add[:args.limit]

    print(f"candidate keys: {len(by_key)}")
    print(f"viable candidate keys: {len(chosen) + shared_only}")
    print(f"unique-image keys: {len(chosen)}")
    print(f"skipped keys with only a shared/generic image: {shared_only}")
    print(f"keys matched to cache CPUs: {len(overlap)}")
    print(f"cache rows covered: {sum(len(cache_by_key[k]) for k in overlap)}")
    print(f"already verified: {skipped}")
    print(f"will promote: {len(to_add)}")

    if args.dry_run:
        for name, candidate in to_add[:30]:
            print(f"  {name} <- {candidate['file']}")
        if len(to_add) > 30:
            print(f"  ... {len(to_add) - 30} more")
        return 0

    manifest_dir = Path(args.manifest).resolve().parent
    promoted = 0
    for name, candidate in to_add:
        source_page = candidate.get("source_page") or ""
        candidate_path = Path(candidate["file"])
        if not candidate_path.is_absolute():
            candidate_path = manifest_dir / candidate_path
        collect_images.promote(
            name,
            candidate_path,
            verified_path=args.verified,
            static_dir=args.static_dir,
            source=candidate.get("source") or "Newegg",
            source_page=source_page,
            image_url=candidate.get("image_url") or "",
        )
        promoted += 1
        if promoted % 50 == 0:
            print(f"promoted {promoted}/{len(to_add)}")
    print(f"promoted {promoted} CPU images")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
