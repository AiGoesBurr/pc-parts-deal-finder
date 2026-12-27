"""Import manually verified product images from CSV.

For bulk collection, prefer ``scripts/image_exporter.user.js`` (one-click CSV)
and ``scripts/collect_images.py`` (download, review and promote local images).

This importer is the quick path for a known remote URL:

1. Paste a row into ``modern_images.template.csv``.
2. Run:
       python scripts/import_images.py modern_images.template.csv

The importer validates the URL and writes ``datasets/verified_images.json``.
Part pages and the image proxy prefer this map over Bing results.
"""
import argparse
import csv
import glob
import json
import os
import re
import sys
from urllib.parse import urljoin

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
import url_guard
OUT_PATH = os.path.join(ROOT, "datasets", "verified_images.json")
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
MAX_BYTES = 8 * 1024 * 1024


def _norm(name):
    return " ".join(str(name or "").lower().split())


def _get(row, *keys):
    lowered = {re.sub(r"[^a-z0-9]+", "_", str(k).strip().lower()).strip("_"): v
               for k, v in row.items()}
    for key in keys:
        value = lowered.get(re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_"))
        if value not in (None, ""):
            return value
    return None


def _valid_url(url):
    if not isinstance(url, str) or not url.startswith("https://") or len(url) >= 2000:
        return False
    return url_guard.public_http_url(url) is not None


def _check_image(url):
    """Return (ok, message). Some CDNs reject HEAD, so use a streamed GET."""
    current = url if _valid_url(url) else None
    if not current:
        return False, "blocked or invalid image URL"
    try:
        for _ in range(6):
            response = requests.get(
                current, headers=HEADERS, stream=True, timeout=15,
                allow_redirects=False,
            )
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                close = getattr(response, "close", None)
                if close:
                    close()
                if not location:
                    return False, "redirect without Location"
                next_url = urljoin(current, location)
                if not _valid_url(next_url):
                    return False, "blocked redirect target"
                current = next_url
                continue
            try:
                if response.status_code >= 400:
                    return False, f"HTTP {response.status_code}"
                ctype = (response.headers.get("Content-Type") or "").lower()
                if ctype and not ctype.startswith("image/"):
                    return False, f"not an image ({ctype})"
                length = response.headers.get("Content-Length")
                if length and int(length) > MAX_BYTES:
                    return False, "image is larger than 8 MB"
                chunk = next(response.iter_content(1024), b"")
                if not chunk:
                    return False, "empty response"
                return True, "ok"
            finally:
                close = getattr(response, "close", None)
                if close:
                    close()
        return False, "too many redirects"
    except Exception as exc:
        return False, str(exc)


def load_store():
    try:
        with open(OUT_PATH, encoding="utf-8") as handle:
            payload = json.load(handle)
        if isinstance(payload, dict) and isinstance(payload.get("images"), dict):
            return payload
    except (OSError, ValueError):
        pass
    return {"version": 1, "images": {}}


def main():
    parser = argparse.ArgumentParser(description="Import verified product images from CSV.")
    parser.add_argument("paths", nargs="+", help="CSV files or glob patterns")
    parser.add_argument("--no-check", action="store_true", help="Skip network validation.")
    parser.add_argument("--dry-run", action="store_true", help="Show what would change.")
    args = parser.parse_args()

    paths = []
    for pattern in args.paths:
        paths.extend(glob.glob(pattern) or [pattern])
    store = load_store()
    images = store["images"]
    added = updated = skipped = 0
    for path in paths:
        if not os.path.exists(path):
            print("missing:", path)
            continue
        with open(path, newline="", encoding="utf-8-sig") as handle:
            for line, row in enumerate(csv.DictReader(handle), start=2):
                name = str(_get(row, "name", "part", "product") or "").strip()
                url = str(_get(row, "image_url", "image", "url") or "").strip()
                source = str(_get(row, "source", "retailer", "maker") or "").strip()
                source_page = str(_get(row, "source_page", "product_page", "page_url") or "").strip()
                if not name or not _valid_url(url):
                    print(f"{path}:{line} skipped invalid name/URL")
                    skipped += 1
                    continue
                if not args.no_check:
                    ok, message = _check_image(url)
                    if not ok:
                        print(f"{path}:{line} skipped image check: {message}")
                        skipped += 1
                        continue
                key = _norm(name)
                record = {
                    "url": url,
                    "source": source or "Manual CSV",
                    "source_page": source_page,
                }
                was_present = key in images
                if was_present and images[key].get("url") == url:
                    skipped += 1
                    continue
                if was_present:
                    updated += 1
                else:
                    added += 1
                images[key] = record
                print(("update" if was_present else "add"), name, "->", url)

    store["version"] = 1
    store["images"] = dict(sorted(images.items()))
    if not args.dry_run:
        os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
        tmp = OUT_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(store, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, OUT_PATH)
    print(f"added={added} updated={updated} skipped={skipped} total={len(images)} -> {OUT_PATH}")


if __name__ == "__main__":
    main()
