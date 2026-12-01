#!/usr/bin/env python3
"""Watch Downloads for Newegg/PCPartPicker price CSVs and image-collector CSVs.

Newegg files import through import_newegg.py. PCPartPicker CPU and GPU tables
import through import_pcpp.py; memory, storage, PSU, motherboard and case tables
import through import_modern_parts.py. Other PCPartPicker tables are moved to
the pcpartpicker-failed folder. Image-collector files (images_*.csv) download
candidates through collect_images.py and are moved to images-imported.

Examples:
    python scripts/watch_newegg_downloads.py
    python scripts/watch_newegg_downloads.py --once --since-minutes 60
    python scripts/watch_newegg_downloads.py --process-existing
    python scripts/watch_newegg_downloads.py --dry-run

data/cache_us.json.gz is refreshed after a successful import.
"""

from __future__ import annotations

import argparse
import gzip
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IMPORTER_NEWEGG = ROOT / "scripts" / "import_newegg.py"
IMPORTER_PCPP_CPU = ROOT / "scripts" / "import_pcpp.py"
IMPORTER_PCPP_PARTS = ROOT / "scripts" / "import_modern_parts.py"
IMPORTER_IMAGES = ROOT / "scripts" / "collect_images.py"
PCPP_PARTS_SLUGS = {"memory", "internal-hard-drive", "power-supply", "motherboard", "case"}
DEFAULT_DOWNLOADS = Path.home() / "Downloads"
LOG_DIR = Path(os.getenv("LOCALAPPDATA", str(Path.home()))) / "pcparts-newegg-watcher"
LOG_PATH = LOG_DIR / "watcher.log"


def log(message: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}"
    print(line, flush=True)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def is_candidate(path: Path) -> bool:
    try:
        name = path.name.lower()
        return (
            path.is_file()
            and path.suffix.lower() == ".csv"
            and (name.startswith("newegg_") or name.startswith("pcpartpicker_")
                 or name.startswith("images_"))
        )
    except OSError:
        return False


def importer_for(path: Path):
    name = path.name.lower()
    if name.startswith("newegg_"):
        return IMPORTER_NEWEGG, "newegg"
    if name.startswith("pcpartpicker_"):
        slug = name[len("pcpartpicker_"):].split("_", 1)[0]
        if slug in ("cpu", "video-card"):
            return IMPORTER_PCPP_CPU, "pcpp"
        if slug in PCPP_PARTS_SLUGS:
            return IMPORTER_PCPP_PARTS, "pcpp"
    if name.startswith("images_"):
        return IMPORTER_IMAGES, "images"
    return None, None


def scan_folder(folder: Path) -> list[Path]:
    try:
        files = [path for path in folder.iterdir() if is_candidate(path)]
    except OSError:
        return []
    return sorted(files, key=lambda path: path.stat().st_mtime)


def unique_destination(folder: Path, source: Path) -> Path:
    destination = folder / source.name
    if not destination.exists():
        return destination
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return folder / f"{source.stem}_{stamp}{source.suffix}"


def move_to(folder: Path, source: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    destination = unique_destination(folder, source)
    shutil.move(str(source), str(destination))
    return destination


def refresh_gzip() -> None:
    source = ROOT / "data" / "cache_us.json"
    if not source.exists():
        return
    destination = source.parent / (source.name + ".gz")
    temporary = source.parent / (source.name + ".gz.tmp")
    with source.open("rb") as src, gzip.open(temporary, "wb", compresslevel=9) as dst:
        shutil.copyfileobj(src, dst)
    os.replace(temporary, destination)


def import_file(path: Path, args) -> bool:
    importer, kind = importer_for(path)
    if importer is None:
        log(f"Unsupported CSV category: {path.name}")
        if not args.dry_run:
            failed = args.pcpp_failed if path.name.lower().startswith("pcpartpicker_") else args.failed
            try:
                log(f"Moved unsupported file to {move_to(failed, path)}")
            except OSError as exc:
                log(f"Could not move unsupported file: {exc}")
        return False

    log(f"Importing {path.name} ({kind})")
    command = [sys.executable, str(importer), str(path)]
    if importer == IMPORTER_PCPP_PARTS:
        command.append("--refresh-prices")
    try:
        result = subprocess.run(
            command,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        log(f"Could not start importer: {exc}")
        return False

    for line in (result.stdout or "").splitlines():
        if line.strip():
            log(f"  {line.rstrip()}")

    if kind == "newegg":
        failed_dir, archive_dir = args.failed, args.archive
    elif kind == "images":
        failed_dir, archive_dir = args.image_failed, args.image_archive
    else:
        failed_dir, archive_dir = args.pcpp_failed, args.pcpp_archive

    if result.returncode != 0:
        log(f"Import failed ({result.returncode}): {(result.stderr or '').strip()}")
        if not args.dry_run:
            try:
                log(f"Moved failed file to {move_to(failed_dir, path)}")
            except OSError as exc:
                log(f"Could not move failed file: {exc}")
        return False

    if not args.dry_run:
        try:
            destination = move_to(archive_dir, path)
            log(f"Imported and moved to {destination}")
        except OSError as exc:
            log(f"Import succeeded but file could not be moved: {exc}")
    return True


def select_initial(files, since_minutes: float, process_existing: bool) -> list[Path]:
    cutoff = time.time() - max(0.0, since_minutes) * 60
    selected = []
    for path in files:
        if process_existing:
            selected.append(path)
            continue
        try:
            if path.stat().st_mtime >= cutoff:
                selected.append(path)
        except OSError:
            continue
    return selected


def process_ready(known: set[Path], pending: dict, args) -> int:
    for path in scan_folder(args.downloads):
        if path not in known:
            known.add(path)
            pending[path] = None
            log(f"Detected {path.name}")

    ready = []
    for path in list(pending):
        try:
            stat = path.stat()
        except OSError:
            pending.pop(path, None)
            continue

        # Give the browser time to finish writing before the first attempt.
        if args.settle and time.time() - stat.st_mtime < args.settle:
            pending[path] = (stat.st_size, stat.st_mtime)
            continue

        current = (stat.st_size, stat.st_mtime)
        if pending[path] == current:
            ready.append(path)
        else:
            pending[path] = current

    imported = 0
    data_imported = False
    for path in ready:
        pending.pop(path, None)
        image_batch = path.name.lower().startswith("images_")
        if args.dry_run:
            log(f"DRY RUN: would import {path.name}")
            imported += 1
            if not image_batch:
                data_imported = True
            continue
        if import_file(path, args):
            imported += 1
            if not image_batch:
                data_imported = True
        # Allow a later download that reuses the same filename to be seen.
        known.discard(path)

    if data_imported and not args.dry_run:
        try:
            refresh_gzip()
            log("Refreshed data/cache_us.json.gz")
        except OSError as exc:
            log(f"Could not refresh gzip snapshot: {exc}")
    return imported


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(
        description="Watch Downloads for Newegg and PCPartPicker CSV exports.",
    )
    parser.add_argument("--downloads", type=Path, default=DEFAULT_DOWNLOADS,
                        help="folder to watch (default: ~/Downloads)")
    parser.add_argument("--archive", type=Path, default=None,
                        help="folder for imported Newegg files (default: <downloads>/newegg-imported)")
    parser.add_argument("--failed", type=Path, default=None,
                        help="folder for failed Newegg imports (default: <downloads>/newegg-failed)")
    parser.add_argument("--pcpp-archive", type=Path, default=None,
                        help="folder for imported PCPartPicker files (default: <downloads>/pcpartpicker-imported)")
    parser.add_argument("--pcpp-failed", type=Path, default=None,
                        help="folder for failed/unsupported PCPartPicker files (default: <downloads>/pcpartpicker-failed)")
    parser.add_argument("--image-archive", type=Path, default=None,
                        help="folder for processed image CSVs (default: <downloads>/images-imported)")
    parser.add_argument("--image-failed", type=Path, default=None,
                        help="folder for failed image CSVs (default: <downloads>/images-failed)")
    parser.add_argument("--interval", type=float, default=3.0,
                        help="seconds between folder scans (default: 3)")
    parser.add_argument("--settle", type=float, default=3.0,
                        help="minimum seconds since the file was last written (default: 3)")
    parser.add_argument("--since-minutes", type=float, default=10.0,
                        help="at startup, pick up files modified within this many minutes (default: 10)")
    parser.add_argument("--process-existing", action="store_true",
                        help="at startup, import every existing newegg_*.csv or pcpartpicker_*.csv, not just recent ones")
    parser.add_argument("--once", action="store_true",
                        help="scan once (two passes) and exit, for Task Scheduler use")
    parser.add_argument("--dry-run", action="store_true",
                        help="show what would be imported without running the importer")
    args = parser.parse_args(argv)

    args.downloads = args.downloads.expanduser().resolve()
    args.archive = (args.archive or (args.downloads / "newegg-imported")).expanduser().resolve()
    args.failed = (args.failed or (args.downloads / "newegg-failed")).expanduser().resolve()
    args.pcpp_archive = (args.pcpp_archive or (args.downloads / "pcpartpicker-imported")).expanduser().resolve()
    args.pcpp_failed = (args.pcpp_failed or (args.downloads / "pcpartpicker-failed")).expanduser().resolve()
    args.image_archive = (args.image_archive or (args.downloads / "images-imported")).expanduser().resolve()
    args.image_failed = (args.image_failed or (args.downloads / "images-failed")).expanduser().resolve()

    if not args.downloads.exists():
        parser.error(f"Downloads folder does not exist: {args.downloads}")
    for importer in (IMPORTER_NEWEGG, IMPORTER_PCPP_CPU, IMPORTER_PCPP_PARTS, IMPORTER_IMAGES):
        if not importer.exists():
            parser.error(f"Importer not found: {importer}")

    files = scan_folder(args.downloads)
    known = set(files)
    pending = {path: None for path in select_initial(files, args.since_minutes, args.process_existing)}

    if pending:
        log(f"Startup: queued {len(pending)} file(s) for import.")
    else:
        log("Startup: no recent exports; waiting for new files.")

    if args.once:
        process_ready(known, pending, args)
        if pending:
            time.sleep(max(0.2, args.interval))
            process_ready(known, pending, args)
        log("One-shot run complete.")
        return

    log(f"Watching {args.downloads} for newegg_*.csv / pcpartpicker_*.csv / images_*.csv (Ctrl+C to stop).")
    try:
        while True:
            process_ready(known, pending, args)
            time.sleep(max(0.2, args.interval))
    except KeyboardInterrupt:
        log("Watcher stopped.")


if __name__ == "__main__":
    main()
