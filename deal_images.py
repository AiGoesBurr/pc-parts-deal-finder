"""Small allowlisted image proxy for remote deal thumbnails."""
import hashlib
import io
import os
import time
from urllib.parse import urlsplit

import requests
from PIL import Image, ImageOps

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
CACHE_DIR = os.path.join(DATA_DIR, "deal_images")
CACHE_TTL = 7 * 86400
MAX_BYTES = 5 * 1024 * 1024
TIMEOUT = (3.05, 8)
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/124.0 Safari/537.36"),
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
}
ALLOWED_HOSTS = (
    "slickdeals.net", "techbargains.com", "dealnews.com", "dlnws.com",
    "bensbargains.com",
    "neweggimages.com", "newegg.com", "media-amazon.com",
    "ssl-images-amazon.com", "walmartimages.com", "bestbuy.com",
    "bbystatic.com", "target.com", "scene7.com", "costco.com",
    "bhphotovideo.com", "adorama.com", "microcenter.com", "samsung.com",
    "dell.com", "lenovo.com", "hp.com", "woot.com", "ebayimg.com",
)


def allowed_url(url):
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    host = (parts.hostname or "").lower()
    return any(host == suffix or host.endswith("." + suffix)
               for suffix in ALLOWED_HOSTS)


def _cache_path(url, width):
    digest = hashlib.sha256(f"{url}|{width}".encode("utf-8")).hexdigest()
    return os.path.join(CACHE_DIR, digest + ".webp")


def _read_cached(path):
    try:
        if time.time() - os.path.getmtime(path) > CACHE_TTL:
            return None
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return None


def _save_cached(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _download(url):
    response = requests.get(
        url, headers=HEADERS, timeout=TIMEOUT, stream=True, allow_redirects=True
    )
    response.raise_for_status()
    content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if not content_type.startswith("image/"):
        return None
    try:
        declared = int(response.headers.get("Content-Length") or 0)
    except ValueError:
        declared = 0
    if declared > MAX_BYTES:
        return None
    payload = bytearray()
    for chunk in response.iter_content(64 * 1024):
        if not chunk:
            continue
        payload.extend(chunk)
        if len(payload) > MAX_BYTES:
            return None
    return bytes(payload)


def fetch(url, width=160):
    """Return a resized WebP for an allowlisted image URL, or None."""
    if not allowed_url(url):
        return None
    try:
        width = max(32, min(320, int(width)))
    except (TypeError, ValueError):
        width = 160
    path = _cache_path(url, width)
    cached = _read_cached(path)
    if cached:
        return cached
    try:
        raw = _download(url)
        if not raw:
            return None
        with Image.open(io.BytesIO(raw)) as image:
            image = ImageOps.exif_transpose(image)
            if image.mode in ("RGBA", "LA") or "transparency" in image.info:
                image = image.convert("RGBA")
                background = Image.new("RGB", image.size, (255, 255, 255))
                background.paste(image, mask=image.split()[-1])
                image = background
            else:
                image = image.convert("RGB")
            image.thumbnail((width, width), Image.LANCZOS)
            out = io.BytesIO()
            image.save(out, "WEBP", quality=82, method=6)
            payload = out.getvalue()
    except (OSError, ValueError, requests.RequestException):
        return None
    try:
        _save_cached(path, payload)
    except OSError:
        pass
    return payload
