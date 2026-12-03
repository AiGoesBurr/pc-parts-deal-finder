import html
import json
import os
import sys
import threading

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import images
import app as app_module


class FakeResponse:
    def __init__(self, text, status=200):
        self.text = text
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


def result(title, murl="https://img.example/a.jpg", purl="https://www.newegg.com/p/abc"):
    return {"t": title, "murl": murl, "purl": purl}


def test_same_part_accepts_the_same_product():
    assert images.same_part("AMD Ryzen 7 7800X3D", "AMD Ryzen 7 7800X3D 8-Core Processor")
    assert images.same_part("AMD Ryzen 7 7800X3D", "Ryzen 7 7800 X3D (8-core)")
    assert images.same_part("Intel Core i5-12400F", "Intel Core i5-12400F Desktop Processor")
    assert images.same_part("NVIDIA GeForce RTX 4070 Ti", "RTX 4070Ti Gaming")
    assert images.same_part("Samsung 990 PRO 2 TB", "Samsung 990 PRO 2TB NVMe SSD")
    assert images.same_part("Corsair Vengeance 32 GB DDR5 6000", "CORSAIR Vengeance DDR5 RAM 32GB 6000MHz")
    assert images.same_part("Patriot Viper II 'Sector 5' Edition 4 GB", "Patriot Viper II Sector 5 Edition 4GB")
    assert images.same_part("Thermalright Peerless Assassin 120 SE", "Thermalright Peerless Assassin 120 SE CPU Cooler")
    assert images.same_part("CORSAIR RM850x 850 W 80+ Gold", "Corsair RM850x 850W 80 Plus Gold")


def test_same_part_rejects_other_models_and_editions():
    assert not images.same_part("AMD Ryzen 7 7800X3D", "AMD Ryzen 9 9950X3D Procesador")
    assert not images.same_part("AMD Ryzen 5 7600", "AMD Ryzen 5 7600X")
    assert not images.same_part("NVIDIA GeForce RTX 4070", "NVIDIA GeForce RTX 4070 Ti")
    assert not images.same_part("NVIDIA GeForce RTX 4070 Ti", "NVIDIA GeForce RTX 4070 Ti SUPER")
    assert not images.same_part("Radeon RX 7900 XTX", "Radeon RX 7900 XT")
    assert not images.same_part("Samsung 990 EVO Plus 2 TB", "Samsung 990 EVO 2TB")
    assert not images.same_part("Samsung 990 PRO 2 TB", "Samsung 990 EVO 2TB")
    assert not images.same_part("Corsair Vengeance 32 GB DDR5 6000", "Corsair Dominator Platinum DDR5 6000")
    assert not images.same_part("Corsair Vengeance 32 GB DDR5 6000", "Corsair Vengeance 16GB DDR5 6000")
    assert not images.same_part("Be quiet! Dark Rock Pro 4", "be quiet! Dark Rock Pro 5 CPU Cooler")
    assert not images.same_part("Crucial CT32G4DFD8266 32 GB", "Celebrity news and photos")
    assert not images.same_part("AMD Ryzen 7 7800X3D", "")


def test_pick_photo_requires_a_retailer_or_maker_page():
    results = [
        result("GeForce RTX 5070 Ti 16GB Graphics Card", murl="https://news.example/x.jpg", purl="https://wccftech.com/story"),
        result("GeForce RTX 5070 Ti 16GB Graphics Card", murl="https://i.example/y.jpg", purl="https://www.newegg.com/p/abc"),
    ]
    assert images.pick_photo("NVIDIA GeForce RTX 5070 Ti", results) == "https://i.example/y.jpg"


def test_pick_photo_skips_insecure_and_unrelated_results():
    results = [
        result("AMD Ryzen 7 7800X3D", murl="http://insecure.example/x.jpg", purl="https://www.amazon.com/dp/1"),
        result("AMD Ryzen 9 9950X3D", murl="https://www.amazon.com/y.jpg", purl="https://www.amazon.com/dp/2"),
    ]
    assert images.pick_photo("AMD Ryzen 7 7800X3D", results) is None


def test_trusted_requires_a_real_retailer_domain():
    assert images._trusted("https://www.amazon.com/dp/1")
    assert images._trusted("https://www.amazon.co.uk/dp/1")
    assert not images._trusted("https://amazon.attacker.example/dp/1")
    assert not images._trusted("https://notamazon.com/dp/1")
    assert not images._trusted("https://newegg.com.attacker.example/p/1")


def test_pick_photo_rejects_lookalike_retailer_hosts():
    results = [
        result("GeForce RTX 5070 Ti 16GB Graphics Card",
               murl="https://i.example/y.jpg",
               purl="https://amazon.attacker.example/dp/1"),
    ]
    assert images.pick_photo("NVIDIA GeForce RTX 5070 Ti", results) is None


def test_bing_results_parses_the_m_attributes(monkeypatch):
    items = [{"murl": "https://a.example/1.jpg", "purl": "https://www.amazon.com/dp/1", "t": "AMD Ryzen 7 7800X3D & more"}]
    cells = "".join('<a class="iusc" m="%s"></a>' % html.escape(json.dumps(item), quote=True) for item in items)
    monkeypatch.setattr(images.requests, "get", lambda *a, **k: FakeResponse("<html>%s</html>" % cells))
    assert images._bing_results("AMD Ryzen 7 7800X3D") == items


def test_deal_photo_reads_only_slickdeals_pages(monkeypatch):
    def no_fetch(*a, **k):
        raise AssertionError("should not fetch")
    monkeypatch.setattr(images.requests, "get", no_fetch)
    assert images._deal_photo("https://evil.example/page") is None
    assert images._deal_photo("http://[::1") is None
    assert images._deal_photo(r"http://127.0.0.1:8080\@slickdeals.net/page") is None


def test_deal_photo_reads_og_image(monkeypatch):
    page = '<html><head><meta property="og:image" content="https://static.slickdeals.net/a.jpg"></head></html>'
    monkeypatch.setattr(images.requests, "get", lambda *a, **k: FakeResponse(page))
    assert images._deal_photo("https://slickdeals.net/f/123-deal") == "https://static.slickdeals.net/a.jpg"


def test_find_photo_caches_misses_and_hits(tmp_path, monkeypatch):
    monkeypatch.setattr(images, "CACHE_PATH", str(tmp_path / "images_v2.json"))
    monkeypatch.setattr(images, "_store", None)
    calls = []

    def lookup(name, link):
        calls.append(name)
        return (None, True)

    monkeypatch.setattr(images, "_lookup", lookup)
    assert images.find_photo("Mystery Part 9000") is None
    assert images.find_photo("Mystery Part 9000") is None
    assert calls == ["Mystery Part 9000"]


def test_find_photo_caps_the_disk_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(images, "CACHE_PATH", str(tmp_path / "images_v2.json"))
    monkeypatch.setattr(images, "MAX_STORE_ENTRIES", 2)
    monkeypatch.setattr(images, "_store", None)
    monkeypatch.setattr(images, "_lookup", lambda name, link: (None, True))
    for name in ("Part One", "Part Two", "Part Three"):
        assert images.find_photo(name) is None
    assert len(images._load_store()) == 2


def test_verified_csv_image_wins_over_lookup(tmp_path, monkeypatch):
    path = tmp_path / "verified_images.json"
    path.write_text(json.dumps({
        "version": 1,
        "images": {"intel arc b580": {"url": "https://cdn.example/arc-b580.jpg", "source": "Newegg"}}
    }), encoding="utf-8")
    monkeypatch.setattr(images, "VERIFIED_PATH", str(path))
    monkeypatch.setattr(images, "_verified", None)
    monkeypatch.setattr(images, "_lookup", lambda name, link: (_ for _ in ()).throw(AssertionError("Bing should not be called")))
    assert images.verified_image_url("Intel Arc B580") == "https://cdn.example/arc-b580.jpg"
    assert images.find_photo("Intel Arc B580") == "https://cdn.example/arc-b580.jpg"


def test_lookup_reports_network_failures_as_unsettled(monkeypatch):
    def down(*a, **k):
        raise requests.ConnectionError("offline")
    monkeypatch.setattr(images.requests, "get", down)
    assert images._lookup("AMD Ryzen 7 7800X3D", None) == (None, False)


def test_lookup_gives_up_when_bing_is_busy(monkeypatch):
    monkeypatch.setattr(images, "_bing_slots", threading.BoundedSemaphore(0))

    def no_fetch(*a, **k):
        raise AssertionError("should not query Bing")
    monkeypatch.setattr(images.requests, "get", no_fetch)
    assert images._lookup("AMD Ryzen 7 7800X3D", None) == (None, False)


def test_find_photo_does_not_cache_failed_lookups(tmp_path, monkeypatch):
    path = tmp_path / "images_v2.json"
    monkeypatch.setattr(images, "CACHE_PATH", str(path))
    monkeypatch.setattr(images, "_store", None)
    calls = []

    def flaky(name, link):
        calls.append(name)
        return (None, False)

    monkeypatch.setattr(images, "_lookup", flaky)
    assert images.find_photo("Some Part") is None
    assert images.find_photo("Some Part") is None
    assert len(calls) == 2
    assert not path.exists()


def test_api_image_redirects_to_a_verified_photo(monkeypatch):
    monkeypatch.setattr(app_module, "find_photo", lambda q, link=None: "https://m.media-amazon.com/images/I/x.jpg")
    r = app_module.app.test_client().get("/api/image?q=AMD+Ryzen+7+7800X3D&cat=cpu")
    assert r.status_code == 302
    assert r.headers["Location"] == "https://m.media-amazon.com/images/I/x.jpg"


def test_api_image_falls_back_to_a_category_placeholder(monkeypatch):
    monkeypatch.setattr(app_module, "find_photo", lambda q, link=None: None)
    r = app_module.app.test_client().get("/api/image?q=Unknown+Part&cat=gpu")
    assert r.status_code == 302
    assert r.headers["Location"].endswith("/api/placeholder?cat=gpu")


def test_placeholder_is_a_labelled_svg():
    r = app_module.app.test_client().get("/api/placeholder?cat=memory")
    assert r.status_code == 200
    assert r.mimetype == "image/svg+xml"
    assert b">RAM<" in r.data


def test_site_og_fallback_is_a_1200x630_png():
    r = app_module.app.test_client().get("/api/og/site.png")
    assert r.status_code == 200
    assert r.mimetype == "image/png"
    assert r.data.startswith(b"\x89PNG\r\n\x1a\n")
    from PIL import Image
    import io
    with Image.open(io.BytesIO(r.data)) as image:
        assert image.size == (1200, 630)


def test_og_png_fallback_is_a_real_png():
    r = app_module.app.test_client().get("/api/og/gpu/intel-arc-b580.png")
    assert r.status_code == 200
    assert r.mimetype == "image/png"
    assert r.data.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(r.data) > 1000


def test_committed_verified_photo_is_used_on_part_page():
    url = images.verified_image_url("Intel Arc B580")
    assert url and url.startswith("https://")
    html = app_module.app.test_client().get("/part/gpu/intel-arc-b580").get_data(as_text=True)
    assert url in html
    assert 'property="og:image" content="' + url in html


def test_part_page_uses_local_verified_image_with_absolute_og(tmp_path, monkeypatch):
    path = tmp_path / "verified_images.json"
    path.write_text(json.dumps({
        "version": 1,
        "images": {
            "intel arc b580": {
                "url": "/static/img/parts/intel-arc-b580-test.jpg",
                "source": "Newegg",
            }
        },
    }), encoding="utf-8")
    monkeypatch.setattr(images, "VERIFIED_PATH", str(path))
    monkeypatch.setattr(images, "_verified", None)

    html = app_module.app.test_client().get("/part/gpu/intel-arc-b580").get_data(as_text=True)
    assert 'src="/static/img/parts/intel-arc-b580-test.jpg"' in html
    assert 'content="http://localhost/static/img/parts/intel-arc-b580-test.jpg"' in html
