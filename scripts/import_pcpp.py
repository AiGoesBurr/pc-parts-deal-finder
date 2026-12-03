#!/usr/bin/env python3
"""Import PCPartPicker CPU and GPU table exports into price overrides.

CPU prices are matched to PassMark rows by model key. GPU prices are matched by
chipset and VRAM. Both are merged with the Newegg overrides; the lower current
price wins.
"""

from __future__ import annotations

import argparse
import csv
import glob
import gzip
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ranking import cpu_model_key, gpu_model_key
from scripts.clean_pcpp_csv import clean_rows

DATA_DIR = ROOT / "data"
DATASETS_DIR = ROOT / "datasets"


def _write_json(path, payload, indent=None):
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=indent)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def read_rows(path: Path):
    with path.open(newline="", encoding="utf-8-sig") as handle:
        return clean_rows(list(csv.reader(handle)))


def parse_price(value):
    match = re.search(r"[\d,]+\.\d{2}", str(value or ""))
    return float(match.group(0).replace(",", "")) if match else None


def parse_int(value):
    match = re.search(r"\d+", str(value or ""))
    return int(match.group(0)) if match else None


def extract_cpu_offers(rows, updated):
    if not rows:
        return None
    headers = rows[0]
    if not {"Name", "Price", "Core Count"} <= set(headers):
        return None
    index = {header: position for position, header in enumerate(headers)}
    offers = {}

    for row in rows[1:]:
        def value(column):
            position = index.get(column)
            return row[position] if position is not None and position < len(row) else ""

        name = value("Name").strip()
        price = parse_price(value("Price"))
        key = cpu_model_key(name)
        if not key or not price or price <= 0:
            continue
        offer = {
            "key": key,
            "name": name,
            "price": price,
            "cores": parse_int(value("Core Count")),
            "tdp": parse_int(value("TDP")),
            "rating": parse_int(value("Rating")),
            "source": "PCPartPicker",
            "updated": updated,
        }
        previous = offers.get(key)
        if previous is None or offer["price"] < previous["price"]:
            offers[key] = offer
    return offers


def extract_gpu_offers(rows, updated):
    if not rows:
        return None
    headers = rows[0]
    if not {"Name", "Chipset", "Price"} <= set(headers):
        return None
    index = {header: position for position, header in enumerate(headers)}
    offers = {}

    for row in rows[1:]:
        def value(column):
            position = index.get(column)
            return row[position] if position is not None and position < len(row) else ""

        chipset = value("Chipset").strip()
        price = parse_price(value("Price"))
        key = gpu_model_key(chipset)
        if not key or not price or price < 50:
            continue
        vram = parse_int(value("Memory"))
        offer = {
            "key": key,
            "vram_gb": vram,
            "name": chipset,
            "card": value("Name").strip() or None,
            "price": price,
            "source": "PCPartPicker",
            "updated": updated,
        }
        offer_key = (key, vram)
        previous = offers.get(offer_key)
        if previous is None or offer["price"] < previous["price"]:
            offers[offer_key] = offer
    return offers


def main(paths, dry_run=False):
    updated = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cpu_offers = {}
    gpu_offers = {}

    for pattern in paths:
        for match in sorted(glob.glob(pattern)) or [pattern]:
            path = Path(match)
            if not path.exists():
                print(f"skip missing: {path}")
                continue
            rows = read_rows(path)
            cpu_found = extract_cpu_offers(rows, updated)
            gpu_found = extract_gpu_offers(rows, updated)
            if cpu_found is not None:
                print(f"{path}: {len(cpu_found)} CPU offers")
                for key, offer in cpu_found.items():
                    previous = cpu_offers.get(key)
                    if previous is None or offer["price"] < previous["price"]:
                        cpu_offers[key] = offer
            elif gpu_found is not None:
                print(f"{path}: {len(gpu_found)} GPU offers")
                for key, offer in gpu_found.items():
                    previous = gpu_offers.get(key)
                    if previous is None or offer["price"] < previous["price"]:
                        gpu_offers[key] = offer
            else:
                print(f"skip (not a PCPartPicker CPU/GPU table): {path}")

    if not cpu_offers and not gpu_offers:
        print("No CPU or GPU prices found; nothing updated.")
        return 2

    cache_path = DATA_DIR / "cache_us.json"
    if not cache_path.exists():
        cache_path = DATA_DIR / "cache.json"
    cache = None
    if cache_path.exists():
        with cache_path.open(encoding="utf-8") as handle:
            cache = json.load(handle)

    if cpu_offers:
        matched = 0
        if cache is not None:
            cache_keys = {cpu_model_key(row.get("name")) for row in cache.get("cpus", [])}
            matched = sum(1 for key in cpu_offers if key in cache_keys)
        print(f"{len(cpu_offers)} PCPartPicker CPU prices; {matched} matched benchmark rows")
    if gpu_offers:
        matched = 0
        if cache is not None:
            cache_keys = {gpu_model_key(row.get("name")) for row in cache.get("gpus", [])}
            matched = sum(1 for key, _ in gpu_offers if key in cache_keys)
        print(f"{len(gpu_offers)} PCPartPicker GPU prices; {matched} matched benchmark rows")

    if dry_run:
        return 0

    dataset_path = DATASETS_DIR / "modern_parts.json"
    try:
        with dataset_path.open(encoding="utf-8") as handle:
            modern = json.load(handle)
    except (OSError, json.JSONDecodeError):
        modern = {}
    if cpu_offers:
        modern["pcpp_cpu_prices"] = sorted(cpu_offers.values(), key=lambda offer: offer["key"])
    if gpu_offers:
        modern["pcpp_gpu_prices"] = sorted(
            gpu_offers.values(), key=lambda offer: (offer["key"], offer.get("vram_gb") or 0))
    _write_json(dataset_path, modern, indent=2)
    print(f"updated {dataset_path}")

    if cache is None:
        print("No cache file found; overrides will apply on the next scrape.")
        return 0

    from cache import _apply_price_overrides

    for name in ("cache_us.json", "cache.json"):
        path = DATA_DIR / name
        if not path.exists():
            continue
        with path.open(encoding="utf-8") as handle:
            data = json.load(handle)
        _apply_price_overrides(data, modern)
        _write_json(path, data)
    print("applied CPU/GPU price overrides")

    source = DATA_DIR / "cache_us.json"
    if source.exists():
        destination = source.parent / (source.name + ".gz")
        temporary = source.parent / (source.name + ".gz.tmp")
        with source.open("rb") as src, gzip.open(temporary, "wb", compresslevel=9) as dst:
            shutil.copyfileobj(src, dst)
        os.replace(temporary, destination)
        print(f"refreshed {destination}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Import PCPartPicker CPU and GPU table exports.")
    parser.add_argument("paths", nargs="+", help="CPU/GPU CSV files or glob patterns")
    parser.add_argument("--dry-run", action="store_true", help="parse and report without writing")
    args = parser.parse_args()
    raise SystemExit(main(args.paths, dry_run=args.dry_run))
