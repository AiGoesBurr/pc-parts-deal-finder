import json
import os
import random
from pathlib import Path

import app as app_module
import cache
from images import verified_image_info

ROOT = Path(__file__).resolve().parents[1]


def test_cache_rows_are_dicts_and_not_exact_duplicates():
    data = cache.load_cache("us") or {}
    for key in cache.DATA_KEYS:
        rows = data.get(key) or []
        assert isinstance(rows, list)
        assert all(isinstance(row, dict) for row in rows)
        identities = [
            tuple(repr(row.get(field)) for field in cache.PART_DEDUPE_KEYS)
            for row in rows
        ]
        assert len(identities) == len(set(identities)), key


def test_local_verified_images_have_responsive_thumbnails():
    payload = json.loads(
        (ROOT / "datasets" / "verified_images.json").read_text(encoding="utf-8")
    )
    missing = []
    for name, entry in payload.get("images", {}).items():
        url = str(entry.get("url") or "")
        if not url.startswith("/static/img/parts/"):
            continue
        original = ROOT / url.lstrip("/")
        if not original.exists():
            missing.append(str(original))
            continue
        for size in (240, 480):
            thumb = ROOT / "static" / "img" / "parts" / "thumbs" / str(size) / (
                original.stem + ".webp"
            )
            if not thumb.exists():
                missing.append(str(thumb))
    assert not missing
    info = verified_image_info(next(
        name for name, entry in payload["images"].items()
        if str(entry.get("url", "")).startswith("/static/img/parts/")
    ))
    assert info and "240w" in info["srcset"] and "480w" in info["srcset"]


def test_prebuilt_links_are_http_only():
    data = cache.load_cache("us") or {}
    for row in data.get("prebuilts") or []:
        for field in ("link", "source_url"):
            value = row.get(field)
            if value:
                assert str(value).startswith(("http://", "https://")), row


def test_prices_are_never_negative():
    data = cache.load_cache("us") or {}
    for key in cache.DATA_KEYS:
        for row in data.get(key) or []:
            price = row.get("price")
            if isinstance(price, (int, float)):
                assert price > 0, (key, row.get("name"))


def test_core_sitemap_urls_resolve():
    client = app_module.app.test_client()
    for path in app_module._core_sitemap_urls():
        assert client.get(path).status_code == 200, path


def test_sampled_part_sitemap_urls_resolve():
    urls = app_module._part_sitemap_urls()
    assert urls
    client = app_module.app.test_client()
    sample = random.Random(7).sample(urls, min(30, len(urls)))
    for path in sample:
        assert client.get(path).status_code == 200, path
