"""Generate small WebP thumbnails for local verified part photos.

The originals are ~1280x960 JPEGs but are displayed at 180px or less. These
thumbnails keep the page light without changing the original image files.
"""
from pathlib import Path
import argparse

from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIR = ROOT / "static" / "img" / "parts"
OUTPUT_DIR = SOURCE_DIR / "thumbs"
SIZES = (240, 480)
EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}


def _prepare(image):
    image = ImageOps.exif_transpose(image)
    if image.mode in ("RGBA", "LA") or "transparency" in image.info:
        image = image.convert("RGBA")
        background = Image.new("RGB", image.size, (255, 255, 255))
        background.paste(image, mask=image.split()[-1])
        return background
    return image.convert("RGB")


def build(path, force=False):
    written = 0
    for size in SIZES:
        destination = OUTPUT_DIR / str(size) / f"{path.stem}.webp"
        if destination.exists() and not force:
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(path) as image:
            thumb = _prepare(image)
            thumb.thumbnail((size, size), Image.LANCZOS)
            thumb.save(destination, "WEBP", quality=82, method=6)
        written += destination.stat().st_size
    return written


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="rebuild existing thumbs")
    args = parser.parse_args()

    sources = sorted(
        path for path in SOURCE_DIR.iterdir()
        if path.is_file() and path.suffix.lower() in EXTENSIONS
    )
    total_bytes = 0
    built = 0
    for path in sources:
        try:
            written = build(path, force=args.force)
        except Exception as exc:
            print(f"skip {path.name}: {exc}")
            continue
        if written:
            built += 1
            total_bytes += written
    print(f"thumbnails built for {built} images, {total_bytes / 1024 / 1024:.1f} MB written")


if __name__ == "__main__":
    main()
