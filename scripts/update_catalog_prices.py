"""Refresh current CPU/GPU catalog price overrides from Newegg listings.

This is a maintainer script, separate from request handling. It uses the same
public Newegg product-search endpoint as the optional build-page quote layer
(``newegg_quote``) to update ``cpu_prices``/``gpu_prices`` in
``datasets/modern_parts.json`` for currently eligible CPUs and GPUs.

Scope:
  * Only currently eligible desktop CPUs/GPUs from the US cache are refreshed.
  * Existing stale overrides for an updated model (both Newegg and PCPartPicker
    lists) are replaced so an old lower price cannot continue to win.
  * Lookup failures, ambiguous GPU VRAM variants and implausible price jumps
    are skipped and reported.
  * Memory/storage/PSU/motherboard/case catalog-wide pricing still comes from
    curated/manual exports or a configured retailer affiliate feed
    (``RETAILER_FEED_URLS``); this script does not bulk-query those categories.

Usage:
    python scripts/update_catalog_prices.py
    python scripts/update_catalog_prices.py --apply
    python scripts/update_catalog_prices.py --workers 3 --report prices.json
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import cache  # noqa: E402
import newegg_quote  # noqa: E402
import ranking  # noqa: E402

DATASET_PATH = os.path.join(ROOT, "datasets", "modern_parts.json")
DEFAULT_WORKERS = 3
LOOKUP_ATTEMPTS = 2
MAX_RATIO_INCREASE = 4.0
MIN_RATIO_DECREASE = 0.25


def _capacity_from_name(name):
    matches = re.findall(r"(\d+)\s*GB\b", str(name or ""), re.I)
    if not matches:
        return None
    try:
        return int(matches[-1])
    except ValueError:
        return None


def _existing_gpu_vrams(modern_parts, key):
    vrams = set()
    for list_key in ("gpu_prices", "pcpp_gpu_prices"):
        for entry in modern_parts.get(list_key) or []:
            if not isinstance(entry, dict) or entry.get("key") != key:
                continue
            value = entry.get("vram_gb")
            if isinstance(value, bool) or value is None:
                continue
            try:
                if float(value) > 0:
                    vrams.add(int(value))
            except (TypeError, ValueError):
                continue
    return vrams


def _plan_targets(current_cache, modern_parts):
    """Build one lookup target per eligible CPU model / GPU variant."""
    targets = []

    cpus = {}
    for row in current_cache.get("cpus") or []:
        if not isinstance(row, dict) or not ranking.is_eligible("cpu", row):
            continue
        key = ranking.cpu_model_key(row.get("name"))
        if not key:
            continue
        previous = cpus.get(key)
        if previous is None or (row.get("mark") or 0) > (previous.get("mark") or 0):
            cpus[key] = row
    for key, row in sorted(cpus.items()):
        query = newegg_quote.query_for_part("cpu", row)
        if not query:
            continue
        targets.append({
            "category": "cpu",
            "key": key,
            "vram_gb": None,
            "query": query,
            "current_price": row.get("price"),
            "row_name": row.get("name"),
        })

    gpus = {}
    for row in current_cache.get("gpus") or []:
        if not isinstance(row, dict) or not ranking.is_eligible("gpu", row):
            continue
        key = ranking.gpu_model_key(row.get("name"))
        if not key:
            continue
        capacity = _capacity_from_name(row.get("name"))
        if capacity is None:
            raw_vram = row.get("vram_gb")
            if isinstance(raw_vram, (int, float)) and not isinstance(raw_vram, bool) and raw_vram > 0:
                capacity = int(raw_vram)
        if capacity is None:
            existing = _existing_gpu_vrams(modern_parts, key)
            if len(existing) == 1:
                capacity = next(iter(existing))
        if capacity is None and len(_existing_gpu_vrams(modern_parts, key)) > 1:
            # Adding one price for an ambiguous key would be wrong for the other
            # VRAM variant; explicit rows such as "RTX 5060 Ti 16GB" still update.
            continue
        variant = (key, capacity)
        if variant in gpus:
            continue
        name = str(row.get("name") or "").strip()
        query = newegg_quote.query_for_part("gpu", row)
        if not query:
            continue
        if capacity is not None and not re.search(r"\b\d+\s*GB\b", query, re.I):
            query = f"{query} {capacity}GB"
        gpus[variant] = {
            "category": "gpu",
            "key": key,
            "vram_gb": capacity,
            "query": query,
            "current_price": row.get("price"),
            "row_name": name,
        }
    targets.extend(gpus[key] for key in sorted(gpus, key=lambda item: (item[0], item[1] if item[1] is not None else -1)))
    return targets


def _lookup(target, search=None):
    search = search or newegg_quote._product_search
    last_error = None
    for attempt in range(LOOKUP_ATTEMPTS):
        try:
            products = search(target["query"])
            product = newegg_quote._pick_product(
                target["category"], target["query"], products
            )
            if not product:
                return {"status": "no_match", "target": target}
            price = newegg_quote._price(product)
            item_number = newegg_quote._clean_name(product.get("ItemNumber"))
            description = newegg_quote._clean_name(
                product.get("WebDescription") or product.get("ViewDescription")
            )
            if price is None or price <= 0 or not item_number or not description:
                return {"status": "no_match", "target": target}
            return {
                "status": "matched",
                "target": target,
                "price": price,
                "item_number": item_number,
                "description": description[:240],
                "url": newegg_quote._item_url(item_number),
            }
        except Exception as exc:
            last_error = exc
            if attempt + 1 < LOOKUP_ATTEMPTS:
                time.sleep(0.8 * (attempt + 1))
    return {
        "status": "error",
        "target": target,
        "error": f"{type(last_error).__name__}: {last_error}"[:200],
    }


def _validate_update(result):
    if result.get("status") != "matched":
        return result.get("error") or "no exact Newegg match"
    target = result["target"]
    price = result.get("price")
    if not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
        return "invalid price"
    category = target["category"]
    maximum = newegg_quote.MAX_PRICE.get(category, 100000)
    if price > maximum:
        return f"price above sanity cap ({price} > {maximum})"
    current = target.get("current_price")
    if isinstance(current, (int, float)) and not isinstance(current, bool) and current > 0:
        ratio = price / current
        if ratio > MAX_RATIO_INCREASE:
            return f"price jump too large ({current} -> {price}, {ratio:.2f}x)"
        if ratio < MIN_RATIO_DECREASE:
            return f"price drop too large ({current} -> {price}, {ratio:.2f}x)"
    return None


def _apply_updates(modern_parts, updates, updated_at=None):
    """Replace stale overrides for updated keys and return a new dataset dict."""
    result = copy.deepcopy(modern_parts)
    stamp = updated_at or datetime.now(timezone.utc).isoformat()
    for list_key in ("cpu_prices", "gpu_prices", "pcpp_cpu_prices", "pcpp_gpu_prices"):
        if not isinstance(result.get(list_key), list):
            result[list_key] = []

    cpu_updates = [item for item in updates if item["category"] == "cpu"]
    gpu_updates = [item for item in updates if item["category"] == "gpu"]

    if cpu_updates:
        keys = {item["key"] for item in cpu_updates}
        result["pcpp_cpu_prices"] = [
            entry for entry in result["pcpp_cpu_prices"]
            if not (isinstance(entry, dict) and entry.get("key") in keys)
        ]
        result["cpu_prices"] = [
            entry for entry in result["cpu_prices"]
            if not (isinstance(entry, dict) and entry.get("key") in keys)
        ]
        for item in sorted(cpu_updates, key=lambda value: value["key"]):
            result["cpu_prices"].append({
                "key": item["key"],
                "name": item["description"],
                "price": item["price"],
                "link": item["url"],
                "source": "Newegg",
                "updated": stamp,
            })

    if gpu_updates:
        gpu_keys = {(item["key"], item["vram_gb"]) for item in gpu_updates}
        gpu_model_keys = {item["key"] for item in gpu_updates}

        def keep_gpu(entry):
            if not isinstance(entry, dict):
                return True
            key = entry.get("key")
            if key not in gpu_model_keys:
                return True
            raw = entry.get("vram_gb")
            vram = int(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None
            if vram is None:
                # Drop legacy/ambiguous key-only overrides when a concrete
                # variant price is being refreshed; otherwise the old entry
                # would still win for rows whose name omits the VRAM size.
                return False
            return (key, vram) not in gpu_keys

        result["pcpp_gpu_prices"] = [
            entry for entry in result["pcpp_gpu_prices"] if keep_gpu(entry)
        ]
        result["gpu_prices"] = [
            entry for entry in result["gpu_prices"] if keep_gpu(entry)
        ]
        for item in sorted(
            gpu_updates,
            key=lambda value: (value["key"], value["vram_gb"] if value["vram_gb"] is not None else -1),
        ):
            result["gpu_prices"].append({
                "key": item["key"],
                "vram_gb": item["vram_gb"],
                "name": item["description"],
                "price": item["price"],
                "link": item["url"],
                "source": "Newegg",
                "updated": stamp,
            })
    return result


def _write_dataset(path, payload):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def refresh(current_cache, modern_parts, *, workers=DEFAULT_WORKERS, search=None,
            dry_run=True, report_path=None):
    targets = _plan_targets(current_cache, modern_parts)
    results = []
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        futures = {pool.submit(_lookup, target, search): target for target in targets}
        for future in as_completed(futures):
            results.append(future.result())

    updates = []
    skipped = []
    for result in sorted(
        results,
        key=lambda item: (
            item["target"]["category"],
            item["target"]["key"],
            item["target"].get("vram_gb") if item["target"].get("vram_gb") is not None else -1,
        ),
    ):
        reason = _validate_update(result)
        target = result["target"]
        if reason:
            skipped.append({
                "category": target["category"],
                "key": target["key"],
                "vram_gb": target.get("vram_gb"),
                "query": target["query"],
                "reason": reason,
            })
            continue
        updates.append({
            "category": target["category"],
            "key": target["key"],
            "vram_gb": target.get("vram_gb"),
            "query": target["query"],
            "previous_price": target.get("current_price"),
            "price": result["price"],
            "description": result["description"],
            "item_number": result["item_number"],
            "url": result["url"],
            "status": result["status"],
        })

    stamp = datetime.now(timezone.utc).isoformat()
    new_parts = _apply_updates(modern_parts, updates, stamp) if updates else copy.deepcopy(modern_parts)
    summary = {
        "generated_at": stamp,
        "dry_run": bool(dry_run),
        "targets": len(targets),
        "matched": len(updates),
        "skipped": len(skipped),
        "updates": updates,
        "skipped_details": skipped,
    }
    if report_path:
        with open(report_path, "w", encoding="utf-8") as handle:
            json.dump(summary, handle, ensure_ascii=False, indent=2)
    if not dry_run and updates:
        _write_dataset(DATASET_PATH, new_parts)
    return summary, new_parts


def main(argv=None):
    global DATASET_PATH
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write datasets/modern_parts.json")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--report", help="optional path for a JSON update/skip report")
    parser.add_argument("--dataset", default=DATASET_PATH, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    current_cache = cache.load_cache("us")
    if not isinstance(current_cache, dict):
        print("No US cache found; run scripts/refresh_data.py first.", file=sys.stderr)
        return 2
    with open(args.dataset, encoding="utf-8") as handle:
        modern_parts = json.load(handle)

    # Allow tests/scripts to redirect the dataset path while keeping refresh()
    # pure with respect to file writes until the final step.
    DATASET_PATH = args.dataset
    summary, _ = refresh(
        current_cache,
        modern_parts,
        workers=args.workers,
        dry_run=not args.apply,
        report_path=args.report,
    )
    print(
        f"targets={summary['targets']} matched={summary['matched']} "
        f"skipped={summary['skipped']} mode={'apply' if args.apply else 'dry-run'}"
    )
    for item in summary["updates"]:
        print(
            f"  {item['category'].upper()} {item['key']}"
            + (f" {item['vram_gb']}GB" if item["vram_gb"] is not None else "")
            + f": {item['previous_price']} -> {item['price']} ({item['item_number']})"
        )
    for item in summary["skipped_details"]:
        print(
            f"  SKIP {item['category'].upper()} {item['key']}"
            + (f" {item['vram_gb']}GB" if item["vram_gb"] is not None else "")
            + f": {item['reason']}"
        )
    if args.apply and summary["matched"]:
        print("updated", DATASET_PATH)
        print("next: run python scripts/refresh_data.py --publish")
    return 0


if __name__ == "__main__":
    sys.exit(main())
