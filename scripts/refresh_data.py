"""Refresh parts caches and write gzipped snapshots for GitHub Actions.

Run locally or from CI:
    python scripts/refresh_data.py
    REGIONS=us,uk,ca python scripts/refresh_data.py
    python scripts/refresh_data.py --region uk --region de
"""
import argparse
import gzip
import json
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import cache  # noqa: E402


def _gzip(src):
    if not os.path.exists(src):
        return None
    dst = src + ".gz"
    tmp = dst + ".tmp"
    with open(src, "rb") as f_in, gzip.open(tmp, "wb", compresslevel=9) as f_out:
        shutil.copyfileobj(f_in, f_out)
    os.replace(tmp, dst)
    return dst


def _cpu_cores_path():
    return os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "datasets", "cpu_cores.json"
    )


def _refresh_cpu_cores():
    """Refresh and merge the bundled TechPowerUp CPU core snapshot."""
    from scrapers.techpowerup import scrape_cpu_cores
    data = scrape_cpu_cores()
    valid = (
        isinstance(data, list)
        and len(data) >= 10
        and all(
            isinstance(item, dict)
            and isinstance(item.get("name"), str)
            and bool(item["name"].strip())
            and isinstance(item.get("cores"), int)
            and item["cores"] > 0
            and isinstance(item.get("socket"), str)
            and bool(item["socket"].strip())
            for item in data
        )
    )
    if not valid:
        raise ValueError("scraped CPU core data failed validation")
    out_path = _cpu_cores_path()
    mapped = {
        item["name"]: {
            "cores": item.get("cores"),
            "threads": item.get("threads"),
            "socket": item.get("socket"),
            "tdp": item.get("tdp"),
        }
        for item in data
    }
    existing = {}
    try:
        with open(out_path, encoding="utf-8") as handle:
            loaded = json.load(handle)
        if isinstance(loaded, dict):
            existing = {
                str(name): record for name, record in loaded.items()
                if isinstance(record, dict)
            }
    except (OSError, ValueError):
        existing = {}
    # TechPowerUp's public page only lists a subset of the database. Merge
    # refreshed rows into the bundled snapshot instead of shrinking it to the
    # page's current row count.
    merged = dict(existing)
    merged.update(mapped)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as handle:
        json.dump(merged, handle, ensure_ascii=False, indent=2)
    return out_path, len(merged), len(mapped)


def _regions(args):
    if args.region:
        regions = args.region
    else:
        regions = [r.strip() for r in os.environ.get("REGIONS", "us").split(",") if r.strip()]
    seen = []
    for region in regions:
        if region in cache.REGION_CURRENCY and region not in seen:
            seen.append(region)
    return seen or ["us"]


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--region", action="append",
                        help="Region code to refresh (repeatable). Defaults to REGIONS or us.")
    parser.add_argument(
        "--publish", action="store_true",
        help="Write tracked gzip snapshots and the CPU core dataset (used by CI).",
    )
    args = parser.parse_args(argv)

    failed = []
    for region in _regions(args):
        try:
            status = cache._do_scrape(region)
            if isinstance(status, dict) and (
                not status.get("ok", True) or status.get("stale")
            ):
                failed.append(region)
                errors = status.get("errors")
                if isinstance(errors, dict):
                    detail = "; ".join(
                        f"{name}: {message}" for name, message in errors.items()
                    )
                else:
                    detail = str(errors or "")
                if status.get("partial"):
                    retained = status.get("kept_previous") or []
                    if retained:
                        detail = (detail + "; " if detail else "") + (
                            "retained: " + ", ".join(retained)
                        )
                    print(
                        f"refresh failed for {region}: partial data obtained"
                        + (f" ({detail})" if detail else "")
                    )
                else:
                    print(
                        f"refresh failed for {region}: no fresh data obtained"
                        + (f" ({detail})" if detail else "")
                    )
                continue
            if args.publish:
                print("wrote", _gzip(cache._cache_path(region)))
                print("wrote", _gzip(cache._history_path(region)))
            else:
                print("refreshed", cache._cache_path(region))
        except Exception as exc:
            failed.append(region)
            print(f"refresh failed for {region}: {exc}")
    if failed:
        print("regions that failed:", ", ".join(failed))

    # Refresh the bundled TechPowerUp CPU core snapshot once per run. If the
    # source is blocked from CI or returns an unexpected layout, keep the
    # existing snapshot rather than overwriting it with garbage.
    if args.publish:
        try:
            out_path, total, refreshed = _refresh_cpu_cores()
            print("wrote", out_path, f"({total} entries; {refreshed} refreshed)")
        except Exception as e:
            print("cpu cores refresh skipped:", e)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
