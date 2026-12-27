"""Download, review and promote product images collected with the userscript.

The browser side mirrors the CSV workflow: ``scripts/image_exporter.user.js``
adds a one-click **Collect images** button to retailer and maker pages. Each
click downloads a CSV containing the product name, image URL, source page and
retailer.

This script turns those CSVs into a reviewable folder::

    python scripts/collect_images.py "Downloads/images_*.csv"

Images are downloaded into ``data/image_candidates/oneclick/<product>/``, filtered
for size/type, deduplicated by content hash, and listed in ``manifest.csv``
plus a visual ``review.html`` contact sheet. After reviewing the candidates,
promote the correct photo for a part::

    python scripts/collect_images.py promote \
        --name "Intel Arc B580" \
        --file data/image_candidates/oneclick/intel-arc-b580/01-abcd1234.jpg

Promotion copies the image into ``static/img/parts/`` and records it in
``datasets/verified_images.json`` so the part page uses a guaranteed local
photo instead of a live image search.
"""
import argparse
import csv
import glob
import hashlib
import html
import io
import json
import os
import re
import subprocess
import sys
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from PIL import Image, ImageDraw, ImageFont, UnidentifiedImageError

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import url_guard
OUT_DIR = ROOT / "data" / "image_candidates" / "oneclick"
VERIFIED_PATH = ROOT / "datasets" / "verified_images.json"
STATIC_PARTS_DIR = ROOT / "static" / "img" / "parts"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
}
MAX_BYTES = 12 * 1024 * 1024
MAX_STORED_PX = 1600


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def norm_name(name):
    return " ".join(str(name or "").lower().split())


def slugify(name):
    value = re.sub(r"[^a-z0-9]+", "-", norm_name(name)).strip("-")
    return (value[:64].rstrip("-") or "part")


def _get(row, *keys):
    lowered = {
        re.sub(r"[^a-z0-9]+", "_", str(key).strip().lower()).strip("_"): value
        for key, value in row.items()
    }
    for key in keys:
        value = lowered.get(re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_"))
        if value not in (None, ""):
            return value
    return None


def _int(value, default=0):
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return default


def read_csv_rows(paths):
    """Read collector CSVs with case/spacing tolerant column names."""
    rows = []
    for pattern in paths:
        for raw_path in glob.glob(pattern) or [pattern]:
            path = Path(raw_path)
            if not path.exists():
                print(f"missing: {path}")
                continue
            with path.open(newline="", encoding="utf-8-sig") as handle:
                for line, row in enumerate(csv.DictReader(handle), start=2):
                    name = str(_get(row, "name", "product", "part") or "").strip()
                    url = str(_get(row, "image_url", "image", "url") or "").strip()
                    if not name or not url.startswith(("http://", "https://")):
                        print(f"{path}:{line} skipped: missing name or HTTPS image URL")
                        continue
                    rows.append({
                        "name": name,
                        "image_url": url,
                        "source": str(_get(row, "source", "retailer", "maker") or "").strip(),
                        "source_page": str(_get(row, "source_page", "product_page", "page_url") or "").strip(),
                        "position": _int(_get(row, "position", "index"), 999),
                        "csv": str(path),
                    })
    return rows


def group_rows(rows):
    grouped = OrderedDict()
    for row in rows:
        grouped.setdefault(norm_name(row["name"]), []).append(row)
    for group in grouped.values():
        group.sort(key=lambda row: row.get("position", 999))
    return grouped


def download_bytes(url, referer=""):
    headers = dict(HEADERS)
    if referer.startswith(("http://", "https://")):
        headers["Referer"] = referer
    current = url_guard.public_http_url(url)
    if not current:
        raise ValueError("blocked image URL")
    try:
        response = None
        for _ in range(6):
            response = requests.get(
                current, headers=headers, stream=True, timeout=25,
                allow_redirects=False,
            )
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                close = getattr(response, "close", None)
                if close:
                    close()
                if not location:
                    raise ValueError("redirect without Location")
                current = url_guard.public_http_url(urljoin(current, location))
                if not current:
                    raise ValueError("blocked redirect target")
                response = None
                continue
            break
        else:
            raise ValueError("too many redirects")
        if response is None:
            raise ValueError("empty response")
        try:
            if response.status_code >= 400:
                raise ValueError(f"HTTP {response.status_code}")
            ctype = (response.headers.get("Content-Type") or "").lower()
            if ctype and not ctype.startswith("image/"):
                raise ValueError(f"not an image ({ctype})")
            length = response.headers.get("Content-Length")
            if length and int(length) > MAX_BYTES:
                raise ValueError("image is larger than 12 MB")
            chunks = []
            size = 0
            for chunk in response.iter_content(64 * 1024):
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ValueError("image is larger than 12 MB")
                chunks.append(chunk)
            data = b"".join(chunks)
        finally:
            close = getattr(response, "close", None)
            if close:
                close()
    except requests.RequestException as exc:
        raise ValueError(str(exc)) from exc
    if not data:
        raise ValueError("empty response")
    return data


def save_candidate(data, destination, min_px=300):
    """Validate, strip metadata, resize and save one JPEG candidate."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            width, height = image.size
            if max(width, height) < min_px or min(width, height) < 100:
                raise ValueError(f"too small ({width}x{height})")
            if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.getchannel("A"))
                clean = background
            else:
                clean = image.convert("RGB")
            clean.thumbnail((MAX_STORED_PX, MAX_STORED_PX), Image.LANCZOS)
            destination.parent.mkdir(parents=True, exist_ok=True)
            clean.save(destination, "JPEG", quality=88, optimize=True, progressive=True)
            return clean.size[0], clean.size[1]
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError(f"not a readable image ({exc})") from exc


def _load_manifest(out_dir):
    path = Path(out_dir) / "manifest.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        images = payload.get("images", []) if isinstance(payload, dict) else []
    except (OSError, ValueError):
        images = []
    kept = []
    for entry in images:
        if not isinstance(entry, dict):
            continue
        if entry.get("file") and (Path(out_dir) / entry["file"]).exists():
            kept.append(entry)
    return kept


def _font(size):
    for candidate in (
        "DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "arial.ttf"),
    ):
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def make_contact_sheet(out_dir, product_slug, entries, cell=320, columns=4):
    """Render one grid image per product so a reviewer can compare candidates fast."""
    entries = entries[:12]
    if not entries:
        return None
    columns = max(1, min(columns, len(entries)))
    rows = (len(entries) + columns - 1) // columns
    gap = 12
    label = 26
    width = columns * cell + (columns + 1) * gap
    height = rows * (cell + label) + (rows + 1) * gap
    sheet = Image.new("RGB", (width, height), (15, 23, 42))
    draw = ImageDraw.Draw(sheet)
    font = _font(16)
    for index, entry in enumerate(entries):
        row, column = divmod(index, columns)
        x = gap + column * (cell + gap)
        y = gap + row * (cell + label + gap)
        draw.rounded_rectangle((x, y, x + cell, y + cell + label), radius=8,
                               fill=(30, 41, 59), outline=(51, 65, 85))
        try:
            with Image.open(Path(out_dir) / entry["file"]) as image:
                thumb = image.convert("RGB")
                thumb.thumbnail((cell - 16, cell - 16), Image.LANCZOS)
                left = x + (cell - thumb.width) // 2
                top = y + (cell - thumb.height) // 2
                sheet.paste(thumb, (left, top))
        except (OSError, UnidentifiedImageError):
            pass
        caption = f"{index + 1:02d}  {entry.get('width')}x{entry.get('height')}"
        draw.text((x + 10, y + cell + 4), caption, font=font, fill=(203, 213, 225))
    destination = Path(out_dir) / product_slug / "contact-sheet.jpg"
    destination.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(destination, "JPEG", quality=86, optimize=True)
    return destination


def _write_manifest(out_dir, images):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    images = sorted(images, key=lambda e: (norm_name(e.get("name")), e.get("file") or ""))
    # Contact sheets are rebuilt from whatever candidates are on disk.
    payload = {"version": 1, "generated_at": _now(), "images": images}
    (out_dir / "manifest.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    fields = ["name", "slug", "file", "image_url", "source", "source_page",
              "width", "height", "bytes", "sha256", "collected_at"]
    with (out_dir / "manifest.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(images)
    grouped = OrderedDict()
    for entry in images:
        grouped.setdefault(entry.get("slug") or slugify(entry.get("name")), []).append(entry)
    for product_slug, entries in grouped.items():
        make_contact_sheet(out_dir, product_slug, entries)
    (out_dir / "review.html").write_text(render_review(out_dir, images), encoding="utf-8")
    return images


def _relative_to_root(path):
    try:
        return Path(path).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return Path(path).resolve().as_posix()


def _promote_command(entry, base):
    rel = str(entry.get("file") or "").replace("\\", "/")
    file_path = f"{base}/{rel}"
    argv = [sys.executable, "scripts/collect_images.py", "promote",
            "--name", str(entry.get("name") or ""), "--file", file_path]
    return subprocess.list2cmdline(argv)


def render_review(out_dir, images):
    """Build a self-contained contact sheet for visually sorting candidates."""
    base = _relative_to_root(out_dir)
    grouped = OrderedDict()
    for entry in images:
        grouped.setdefault(norm_name(entry.get("name")), []).append(entry)
    cards = []
    for group_index, group in enumerate(grouped.values()):
        first = group[0]
        figures = []
        for entry in group:
            rel = str(entry.get("file") or "").replace("\\", "/")
            file_path = f"{base}/{rel}"
            size_kb = max(1, round((entry.get("bytes") or 0) / 1024))
            command = html.escape(_promote_command(entry, base), quote=True)
            source_link = html.escape(entry.get("source_page") or "", quote=True)
            image_link = html.escape(entry.get("image_url") or "", quote=True)
            name_value = html.escape(first.get("name") or "", quote=True)
            source_value = html.escape(entry.get("source") or "", quote=True)
            page_value = html.escape(entry.get("source_page") or "", quote=True)
            figures.append(f"""
              <figure>
                <a href="{html.escape(rel, quote=True)}" target="_blank" rel="noopener">
                  <img src="{html.escape(rel, quote=True)}" alt="{name_value}" loading="lazy">
                </a>
                <figcaption>
                  <strong>{html.escape(Path(rel).name)}</strong>
                  <span>{entry.get('width')}×{entry.get('height')} · {size_kb} KB</span>
                  <span class="src">{html.escape(entry.get('source') or '')}</span>
                  <span class="links">
                    <a href="{image_link}" target="_blank" rel="noopener">image URL</a>
                    {f'<a href="{source_link}" target="_blank" rel="noopener">product page</a>' if source_link else ''}
                  </span>
                  <label class="pick">
                    <input type="radio" name="pick-{group_index}" value="{html.escape(file_path, quote=True)}"
                           data-name="{name_value}" data-source="{source_value}" data-source-page="{page_value}">
                    Use this photo
                  </label>
                  <code>{html.escape(rel)}</code>
                  <button type="button" data-command="{command}">Copy promote command</button>
                </figcaption>
              </figure>""")
        sheet = Path(out_dir) / (first.get("slug") or slugify(first.get("name"))) / "contact-sheet.jpg"
        sheet_link = ""
        if sheet.exists():
            rel_sheet = html.escape(sheet.relative_to(Path(out_dir)).as_posix(), quote=True)
            sheet_link = f' · <a href="{rel_sheet}" target="_blank" rel="noopener">contact sheet</a>'
        cards.append(f"""
          <section>
            <h2>{html.escape(first.get('name') or '')}</h2>
            <p>{len(group)} candidate{'s' if len(group) != 1 else ''} · {html.escape(first.get('source') or '')}{sheet_link}</p>
            <div class="grid">{''.join(figures)}</div>
          </section>""")
    body = "".join(cards) or "<p>No candidates yet.</p>"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Product image review</title>
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 28px; background: #0f172a; color: #f1f5f9;
         font: 14px/1.5 system-ui, sans-serif; }}
  header {{ max-width: 1200px; margin: 0 auto 22px; }}
  h1 {{ margin: 0 0 6px; font-size: 24px; }}
  h2 {{ margin: 0 0 2px; font-size: 18px; }}
  p {{ margin: 0 0 14px; color: #94a3b8; }}
  section {{ max-width: 1200px; margin: 0 auto 26px; padding: 16px;
             background: #111c31; border: 1px solid #334155; border-radius: 12px; }}
  .grid {{ display: grid; gap: 14px; grid-template-columns: repeat(auto-fill,minmax(220px,1fr)); }}
  figure {{ margin: 0; background: #1e293b; border: 1px solid #334155; border-radius: 8px;
            overflow: hidden; }}
  figure img {{ display: block; width: 100%; height: 190px; object-fit: contain;
                background: #020617; }}
  figcaption {{ display: flex; flex-direction: column; gap: 4px; padding: 10px; font-size: 12px; }}
  figcaption span {{ color: #94a3b8; }}
  .links {{ display: flex; gap: 10px; }}
  .pick {{ display: flex; gap: 6px; align-items: center; color: #f1f5f9; margin-top: 2px; }}
  a {{ color: #60a5fa; }}
  code {{ color: #cbd5e1; overflow-wrap: anywhere; }}
  button {{ margin-top: 4px; align-self: flex-start; background: #2563eb; color: #fff;
            border: 0; border-radius: 6px; padding: 6px 10px; font: inherit; cursor: pointer; }}
  button:disabled {{ background: #334155; color: #94a3b8; cursor: default; }}
  .toolbar {{ position: sticky; top: 0; z-index: 2; max-width: 1200px; margin: 0 auto 22px;
              display: flex; gap: 12px; align-items: center; flex-wrap: wrap;
              padding: 12px 16px; background: #111c31; border: 1px solid #334155; border-radius: 12px; }}
  .toolbar span {{ color: #94a3b8; }}
  .hint {{ max-width: 1200px; margin: 0 auto 22px; color: #94a3b8; }}
  .hint code {{ background: #1e293b; padding: 2px 5px; border-radius: 4px; }}
</style>
</head>
<body>
<header>
  <h1>Product image review</h1>
  <p>Pick the photo that shows the exact product. Only promote images you have visually checked.</p>
</header>
<p class="hint">Select one photo per product, then download the selections CSV and run
<code>python scripts/collect_images.py promote-review verified_images.csv</code>.
Promoted images are copied to <code>static/img/parts/</code> and added to
<code>datasets/verified_images.json</code>. You can also copy a single promote
command from any candidate.</p>
<div class="toolbar">
  <strong>Selections</strong>
  <span id="pick-count">0 photos selected</span>
  <button type="button" id="download-picks" disabled>Download selections CSV</button>
</div>
{body}
<script>
const picks = Array.from(document.querySelectorAll('input[type="radio"][data-name]'));
const pickCount = document.getElementById('pick-count');
const downloadPicks = document.getElementById('download-picks');
function updatePicks() {{
  const count = picks.filter(input => input.checked).length;
  pickCount.textContent = count + ' photo' + (count === 1 ? '' : 's') + ' selected';
  downloadPicks.disabled = count === 0;
}}
picks.forEach(input => input.addEventListener('change', updatePicks));
function csvCell(value) {{
  return '"' + String(value == null ? '' : value).replace(/"/g, '""') + '"';
}}
downloadPicks.addEventListener('click', () => {{
  const header = ['name', 'file', 'source', 'source_page', 'verified'];
  const rows = picks.filter(input => input.checked).map(input => ({{
    name: input.dataset.name,
    file: input.value,
    source: input.dataset.source,
    source_page: input.dataset.sourcePage,
    verified: 'yes',
  }}));
  const csv = '\\ufeff' + [header.join(',')].concat(
    rows.map(row => header.map(key => csvCell(row[key])).join(','))
  ).join('\\r\\n') + '\\r\\n';
  const blob = new Blob([csv], {{ type: 'text/csv;charset=utf-8' }});
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob);
  link.download = 'verified_images.csv';
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 4000);
}});
document.querySelectorAll('[data-command]').forEach(button => {{
  button.addEventListener('click', async () => {{
    const command = button.dataset.command;
    try {{
      await navigator.clipboard.writeText(command);
      button.textContent = 'Copied';
    }} catch (error) {{
      window.prompt('Copy this command', command);
    }}
  }});
}});
updatePicks();
</script>
</body>
</html>
"""


def collect(rows, out_dir, per_product=8, min_px=300, refresh=False, fetch=None, log=print):
    """Download candidates for every product in ``rows`` and return the manifest."""
    out_dir = Path(out_dir)
    fetch = fetch or download_bytes
    grouped = group_rows(rows)
    if not grouped:
        log("No usable rows found.")
        return _write_manifest(out_dir, _load_manifest(out_dir))

    images = _load_manifest(out_dir)
    if refresh:
        names = set(grouped)
        for entry in list(images):
            if norm_name(entry.get("name")) in names:
                try:
                    (out_dir / entry["file"]).unlink()
                except OSError:
                    pass
                images.remove(entry)

    known_urls = {(norm_name(e.get("name")), e.get("image_url")) for e in images}
    known_shas = {
        (norm_name(e.get("name")), e.get("sha256"))
        for e in images if e.get("sha256")
    }
    errors = 0

    for key, group in grouped.items():
        name = group[0]["name"]
        product_slug = slugify(name)
        existing = [e for e in images if norm_name(e.get("name")) == key]
        count = len(existing)
        if count >= per_product and not refresh:
            log(f"skip {name}: already has {count} candidates")
            continue
        for row in group:
            if count >= per_product:
                break
            url = row["image_url"]
            if (key, url) in known_urls:
                continue
            try:
                data = fetch(url, row.get("source_page") or "")
                sha = hashlib.sha256(data).hexdigest()
                if (key, sha) in known_shas:
                    log(f"skip duplicate image for {name}: {url}")
                    continue
                filename = f"{count + 1:02d}-{sha[:8]}.jpg"
                destination = out_dir / product_slug / filename
                width, height = save_candidate(data, destination, min_px=min_px)
            except ValueError as exc:
                errors += 1
                log(f"reject {name}: {exc} ({url})")
                continue
            entry = {
                "name": name,
                "slug": product_slug,
                "file": f"{product_slug}/{filename}",
                "image_url": url,
                "source": row.get("source") or (urlsplit(url).hostname or ""),
                "source_page": row.get("source_page") or "",
                "width": width,
                "height": height,
                "bytes": destination.stat().st_size,
                "sha256": sha,
                "collected_at": _now(),
            }
            images.append(entry)
            known_urls.add((key, url))
            known_shas.add((key, sha))
            count += 1
            log(f"add {name}: {entry['file']} ({width}x{height})")

    images = _write_manifest(out_dir, images)
    log("")
    log(f"{len(images)} candidate image{'s' if len(images) != 1 else ''} "
        f"for {len({norm_name(e.get('name')) for e in images})} product"
        f"{'s' if len({norm_name(e.get('name')) for e in images}) != 1 else ''} "
        f"({errors} rejected) -> {out_dir}")
    log(f"review: {out_dir / 'review.html'}")
    log(f"manifest: {out_dir / 'manifest.csv'}")
    return images


def _load_verified(path):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(payload, dict) and isinstance(payload.get("images"), dict):
            return payload
    except (OSError, ValueError):
        pass
    return {"version": 1, "images": {}}


def promote(name, image_path, verified_path=VERIFIED_PATH, static_dir=STATIC_PARTS_DIR,
            source="", source_page="", image_url="", min_px=200):
    """Copy a reviewed candidate into static storage and record it as verified."""
    name = str(name or "").strip()
    if not name:
        raise ValueError("name is required")
    image_path = Path(image_path)
    if not image_path.exists():
        raise ValueError(f"image not found: {image_path}")
    data = image_path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    static_dir = Path(static_dir)
    static_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{slugify(name)}-{sha[:8]}.jpg"
    destination = static_dir / filename
    if not destination.exists():
        save_candidate(data, destination, min_px=min_px)
    with Image.open(destination) as image:
        width, height = image.size

    payload = _load_verified(verified_path)
    images = payload["images"]
    key = norm_name(name)
    previous = images.get(key) if isinstance(images.get(key), dict) else None
    url = f"/static/img/parts/{filename}"
    images[key] = {
        "url": url,
        "source": source or "Reviewed image",
        "source_page": source_page,
        "image_url": image_url,
        "width": width,
        "height": height,
        "sha256": sha,
        "added_at": _now(),
    }
    payload["version"] = 1
    payload["images"] = dict(sorted(images.items()))

    if previous and previous.get("url") != url:
        old_url = str(previous.get("url") or "")
        if old_url.startswith("/static/img/parts/"):
            still_used = any(
                entry.get("url") == old_url
                for other_key, entry in images.items()
                if other_key != key and isinstance(entry, dict)
            )
            if not still_used:
                try:
                    (static_dir / Path(old_url).name).unlink()
                except OSError:
                    pass

    verified_path = Path(verified_path)
    verified_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = verified_path.with_suffix(verified_path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, verified_path)
    return {"name": name, "url": url, "file": str(destination), "width": width, "height": height}


def promote_review(path, **kwargs):
    """Promote every row in a review CSV whose ``verified`` column is truthy."""
    promoted = []
    with open(path, newline="", encoding="utf-8-sig") as handle:
        for line, row in enumerate(csv.DictReader(handle), start=2):
            yes = str(_get(row, "verified", "approved", "pick") or "").strip().lower()
            if yes not in ("1", "true", "yes", "y"):
                continue
            name = str(_get(row, "name", "product", "part") or "").strip()
            file = str(_get(row, "file", "image", "path") or "").strip()
            if not name or not file:
                print(f"{path}:{line} skipped: needs name and file")
                continue
            promote_kwargs = dict(kwargs)
            source = str(_get(row, "source", "retailer") or "").strip()
            source_page = str(_get(row, "source_page", "product_page") or "").strip()
            if source:
                promote_kwargs["source"] = source
            if source_page:
                promote_kwargs["source_page"] = source_page
            result = promote(name, file, **promote_kwargs)
            promoted.append(result)
            print(f"verified {name} -> {result['url']}")
    return promoted


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    commands = {"collect", "promote", "promote-review"}
    if not argv or (argv[0] not in commands and not argv[0].startswith("-")):
        argv = ["collect"] + argv

    parser = argparse.ArgumentParser(description="Collect and review product images from userscript CSVs.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_collect = sub.add_parser("collect", help="Download image candidates and build a review sheet.")
    p_collect.add_argument("paths", nargs="+", help="Collector CSV files or glob patterns.")
    p_collect.add_argument("--out", default=str(OUT_DIR), help="Candidate output folder.")
    p_collect.add_argument("--per-product", type=int, default=8, help="Maximum candidates per product.")
    p_collect.add_argument("--min-px", type=int, default=300,
                           help="Reject images whose longest side is smaller than this (default: 300).")
    p_collect.add_argument("--refresh", action="store_true", help="Replace candidates for products in these CSVs.")
    p_collect.add_argument("--dry-run", action="store_true", help="List what would be downloaded.")

    p_promote = sub.add_parser("promote", help="Use one reviewed candidate on the site.")
    p_promote.add_argument("--name", required=True, help="Exact part name used on the site.")
    p_promote.add_argument("--file", required=True, help="Reviewed candidate image path.")
    p_promote.add_argument("--source", default="", help="Retailer or maker name.")
    p_promote.add_argument("--source-page", default="", help="Product page URL.")
    p_promote.add_argument("--verified", default=str(VERIFIED_PATH), help="Verified image JSON path.")
    p_promote.add_argument("--static-dir", default=str(STATIC_PARTS_DIR), help="Local image folder.")

    p_review = sub.add_parser("promote-review", help="Promote rows marked verified in a CSV.")
    p_review.add_argument("path", help="CSV with name,file,verified columns.")
    p_review.add_argument("--verified", default=str(VERIFIED_PATH), help="Verified image JSON path.")
    p_review.add_argument("--static-dir", default=str(STATIC_PARTS_DIR), help="Local image folder.")

    args = parser.parse_args(argv)

    if args.command == "collect":
        rows = read_csv_rows(args.paths)
        if args.dry_run:
            grouped = group_rows(rows)
            for key, group in grouped.items():
                print(f"{group[0]['name']}: {len(group)} candidate URLs")
            print(f"{len(rows)} rows in {len(grouped)} products")
            return 0
        collect(rows, Path(args.out), per_product=args.per_product,
                min_px=args.min_px, refresh=args.refresh)
        return 0

    if args.command == "promote":
        result = promote(args.name, args.file, verified_path=Path(args.verified),
                         static_dir=Path(args.static_dir), source=args.source,
                         source_page=args.source_page)
        print(f"verified {result['name']} -> {result['url']}")
        print(f"stored {result['file']} ({result['width']}x{result['height']})")
        return 0

    promote_review(args.path, verified_path=Path(args.verified), static_dir=Path(args.static_dir))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
