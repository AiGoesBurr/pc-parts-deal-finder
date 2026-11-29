#!/usr/bin/env python3
"""Repair old PCPartPicker table exports.

The v1 exporter captured hidden spec labels, the empty checkbox column, rating
suffixes and "Add" button text. This rewrites one or more CSVs into a clean
``*_clean.csv`` file.
"""

import argparse
import csv
import glob
import re
from pathlib import Path


def clean_cell(value, header):
    text = re.sub(r"\s+", " ", value or "").strip()
    label = (header or "").strip()
    if label and text.lower().startswith(label.lower()):
        text = text[len(label):].strip()
    if label.lower() == "name":
        text = re.sub(r"\s*\(\d[\d,]*\)\s*$", "", text).strip()
    elif label.lower() == "rating":
        text = text.replace("(", "").replace(")", "").strip()
    elif label.lower() == "price":
        match = re.search(r"\$?\s*[\d,]+\.\d{2}", text)
        text = re.sub(r"\s+", "", match.group(0)) if match else ""
    return text


def clean_rows(rows):
    if not rows:
        return []
    keep = [(str(header or "").strip(), index)
            for index, header in enumerate(rows[0])
            if str(header or "").strip()]
    headers = [header for header, _ in keep]
    cleaned = []
    seen = set()
    for source in rows[1:]:
        row = [clean_cell(source[index] if index < len(source) else "", header)
               for header, index in keep]
        if not any(row):
            continue
        key = row[0].lower()
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        cleaned.append(row)
    return [headers] + cleaned


def main(paths):
    for pattern in paths:
        matches = sorted(glob.glob(pattern)) or [pattern]
        for match in matches:
            path = Path(match)
            if not path.exists():
                print(f"skip missing: {path}")
                continue
            with path.open(newline="", encoding="utf-8-sig") as handle:
                rows = list(csv.reader(handle))
            cleaned = clean_rows(rows)
            output = path.with_name(path.stem + "_clean.csv")
            with output.open("w", newline="", encoding="utf-8") as handle:
                csv.writer(handle).writerows(cleaned)
            print(f"{path} -> {output} ({max(0, len(cleaned) - 1)} rows)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Clean old PCPartPicker CSV exports.")
    parser.add_argument("paths", nargs="+", help="CSV files or glob patterns")
    main(parser.parse_args().paths)
