"""Small allowlisted image proxy for remote deal thumbnails."""
import hashlib
import io
import os
import threading
import time
from urllib.parse import urljoin

from PIL import Image, ImageOps

import pinned_http
import url_guard

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
CACHE_DIR = os.path.join(DATA_DIR, "deal_images")
CACHE_TTL = 7 * 86400
CACHE_MAX_BYTES = 256 * 1024 * 1024
CACHE_MAX_FILES = 4000
MAX_BYTES = 5 * 1024 * 1024
MAX_PIXELS = 40_000_000
MAX_REDIRECTS = 4
TIMEOUT = (3.05, 8)
# Make Pillow reject oversized images before decoding instead of relying only
# on the explicit size check below.
Image.MAX_IMAGE_PIXELS = MAX_PIXELS
_CACHE_LOCK = threading.Lock()
_CACHE_WRITES = 0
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
    return url_guard.normalize_http_url(url, ALLOWED_HOSTS) is not None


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
    global _CACHE_WRITES
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(temporary, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    with _CACHE_LOCK:
        _CACHE_WRITES += 1
        if _CACHE_WRITES % 50 != 0:
            return
    _prune_cache()


def _prune_cache():
    """Bound the on-disk image cache by entry count and total bytes."""
    entries = []
    total = 0
    try:
        with os.scandir(CACHE_DIR) as scan:
            for entry in scan:
                if not entry.name.endswith(".webp"):
                    continue
                try:
                    stat = entry.stat()
                except OSError:
                    continue
                if not entry.is_file():
                    continue
                entries.append((stat.st_mtime, entry.path, stat.st_size))
                total += stat.st_size
    except OSError:
        return
    if len(entries) <= CACHE_MAX_FILES and total <= CACHE_MAX_BYTES:
        return
    entries.sort()
    count = len(entries)
    for _, stale_path, size in entries:
        if count <= CACHE_MAX_FILES and total <= CACHE_MAX_BYTES:
            break
        try:
            os.remove(stale_path)
        except OSError:
            continue
        count -= 1
        total -= size


def _open_pinned(url, headers, timeout):
    return pinned_http.open_pinned(url, headers=headers, timeout=timeout)


def _download(url):
    """Fetch an allowlisted image without following redirects off the list."""
    for _ in range(MAX_REDIRECTS + 1):
        try:
            response = _open_pinned(url, HEADERS, TIMEOUT)
        except (pinned_http.UnsafeTarget, pinned_http.PinnedFetchError):
            return None
        try:
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                if not location:
                    return None
                url = url_guard.normalize_http_url(
                    urljoin(url, location), ALLOWED_HOSTS
                )
                if not url:
                    return None
                continue
            if response.status_code >= 400:
                return None
            content_type = (
                response.headers.get("Content-Type") or ""
            ).split(";")[0].strip().lower()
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
        finally:
            close = getattr(response, "close", None)
            if close:
                close()
    return None


def fetch(url, width=160):
    """Return a resized WebP for an allowlisted image URL, or None."""
    url = url_guard.normalize_http_url(url, ALLOWED_HOSTS)
    if not url:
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
            if image.width * image.height > MAX_PIXELS:
                return None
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
    except (OSError, ValueError, pinned_http.UnsafeTarget,
            pinned_http.PinnedFetchError, Image.DecompressionBombError):
        return None
    try:
        _save_cached(path, payload)
    except OSError:
        pass
    return payload
