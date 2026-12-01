"""Process a folder of image-collector CSVs into per-category review batches.

Drop ``images_*.csv`` files into ``inbox/`` and run::

    py -3.11 scripts/collect_inbox.py

Each CSV is grouped by its product type (CPU, memory, motherboard, case, PSU,
storage, external storage, GPU). Images are downloaded into
``data/image_candidates/inbox/<category>/`` and an index page links every
review gallery.
"""
import argparse
import html
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import collect_images  # noqa: E402

DEFAULT_INBOX = ROOT / "inbox"
DEFAULT_OUT = ROOT / "data" / "image_candidates" / "inbox"

LABEL_RULES = {
    "external": {
        "portable ssd": 8, "external ssd": 8, "external hard drive": 8, "external drive": 7,
    },
    "cpu": {
        "processor": 5, "core ultra": 4, "core i3": 3, "core i5": 3,
        "core i7": 3, "core i9": 3, "ryzen": 2,
    },
    "motherboard": {
        "motherboard": 8, "socket am": 3, "lga ": 3, "x870": 2,
        "x670": 2, "b650": 2, "b760": 2, "z790": 2, "b550": 2,
    },
    "gpu": {
        "graphics card": 7, "geforce": 5, "rtx ": 5, "gtx ": 5,
        "radeon rx": 5, "arc b": 4, "arc a": 4,
    },
    "memory": {
        "ddr4": 3, "ddr5": 3, "memory kit": 6, "desktop memory": 6, "ram ": 4,
    },
    "case": {
        "computer case": 8, "gaming case": 8, "mid tower": 7, "mid-tower": 7,
        "chassis": 8, "case": 3,
    },
    "psu": {
        "power supply": 8, "80+ gold": 6, "80+ platinum": 6,
        "fully modular": 4, "watt psu": 6,
    },
    "storage": {
        "ssd": 5, "nvme": 5, "hard drive": 6, "hdd": 5, "sata iii": 4,
    },
}
LABEL_PRIORITY = ["external", "cpu", "motherboard", "gpu", "memory", "case", "psu", "storage"]


def infer_label(rows):
    text = " ".join((row.get("name") or "").lower() for row in rows[:8])
    scores = {}
    for label, phrases in LABEL_RULES.items():
        score = sum(weight for phrase, weight in phrases.items() if phrase in text)
        if score:
            scores[label] = score
    if not scores:
        return "batch"
    return max(
        scores,
        key=lambda label: (scores[label], -LABEL_PRIORITY.index(label)),
    )


def unique_label(label, used):
    candidate = label
    index = 2
    while candidate in used:
        candidate = f"{label}-{index}"
        index += 1
    used.add(candidate)
    return candidate


def process_file(path, out_dir, per_product):
    rows = collect_images.read_csv_rows([str(path)])
    if not rows:
        return {"file": path, "rows": 0, "images": 0, "label": "", "out": out_dir}
    images = collect_images.collect(
        rows, out_dir, per_product=per_product, log=lambda *args: None
    )
    return {
        "file": path,
        "rows": len(rows),
        "images": len(images),
        "label": out_dir.name,
        "out": out_dir,
    }


def write_index(out_root, results):
    cards = []
    for result in sorted(results, key=lambda item: item["label"]):
        rel = f"{result['label']}/review.html"
        cards.append(f"""
          <a class="card" href="{html.escape(rel, quote=True)}">
            <strong>{html.escape(result['label'].replace('-', ' ').title())}</strong>
            <span>{result['images']} images · {result['rows']} rows</span>
            <code>{html.escape(result['file'].name)}</code>
          </a>""")
    total_images = sum(item["images"] for item in results)
    total_rows = sum(item["rows"] for item in results)
    body = "".join(cards) or "<p>No image CSVs found.</p>"
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Image inbox</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{ margin: 0; padding: 28px; background: #0f172a; color: #f1f5f9;
         font: 14px/1.5 system-ui, sans-serif; }}
  header {{ max-width: 1100px; margin: 0 auto 22px; }}
  h1 {{ margin: 0 0 4px; }}
  p {{ color: #94a3b8; }}
  .grid {{ max-width: 1100px; margin: 0 auto; display: grid; gap: 14px;
           grid-template-columns: repeat(auto-fill,minmax(240px,1fr)); }}
  .card {{ display: flex; flex-direction: column; gap: 4px; padding: 16px;
           background: #111c31; border: 1px solid #334155; border-radius: 10px;
           color: #f1f5f9; text-decoration: none; }}
  .card:hover {{ border-color: #60a5fa; }}
  .card span {{ color: #94a3b8; font-size: 12px; }}
  .card code {{ color: #64748b; font-size: 11px; overflow-wrap: anywhere; }}
</style></head>
<body>
<header>
  <h1>Image inbox</h1>
  <p>{total_images} images from {total_rows} rows. Open a category to select photos.</p>
</header>
<div class="grid">{body}</div>
</body></html>"""
    out_root.mkdir(parents=True, exist_ok=True)
    (out_root / "index.html").write_text(page, encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Process image CSVs from inbox/ by category.")
    parser.add_argument("--inbox", type=Path, default=DEFAULT_INBOX)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--per-product", type=int, default=1)
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args(argv)

    files = sorted(args.inbox.glob("images_*.csv"))
    if not files:
        print(f"No images_*.csv files in {args.inbox}")
        return 1
    print(f"Found {len(files)} CSV file(s) in {args.inbox}")

    used = set()
    jobs = []
    for path in files:
        rows = collect_images.read_csv_rows([str(path)])
        label = unique_label(infer_label(rows), used)
        out_dir = args.out / label
        if args.refresh and out_dir.exists():
            import shutil
            shutil.rmtree(out_dir)
        jobs.append((path, out_dir))

    results = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {
            pool.submit(process_file, path, out_dir, args.per_product): (path, out_dir)
            for path, out_dir in jobs
        }
        for future in as_completed(futures):
            path, out_dir = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                print(f"FAILED {path.name}: {exc}")
                continue
            results.append(result)
            print(f"{result['label']}: {result['images']} images from {result['rows']} rows")

    write_index(args.out, results)
    total = sum(item["images"] for item in results)
    print(f"\n{total} images across {len(results)} categories -> {args.out}")
    print(f"index: {args.out / 'index.html'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
