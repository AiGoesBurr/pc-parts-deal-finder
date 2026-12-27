import io
import json
import os
import sys

from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import scripts.gather_images as gi


def test_query_for_keeps_model_and_specs():
    memory = {
        "name": "Corsair Vengeance 16 GB", "cat": "memory", "brand": "Corsair",
        "model": "Vengeance 16 GB", "capacity_gb": 16, "module_type": "DDR5",
        "speed_ghz": 6.0,
    }
    query = gi.query_for(memory)
    assert "Corsair Vengeance 16" in query
    assert "16GB" in query
    assert "DDR5" in query
    assert "6000MHz" in query
    assert "RAM" in query

    psu = {"name": "Corsair RM850x", "cat": "psu", "brand": "Corsair",
           "model": "RM850x", "wattage": 850}
    assert "850W" in gi.query_for(psu)
    assert "power supply" in gi.query_for(psu)

    storage = {"name": "Samsung 990 PRO", "cat": "storage", "brand": "Samsung",
               "model": "990 PRO", "capacity_gb": 2000}
    assert "2TB" in gi.query_for(storage)
    assert "SSD" in gi.query_for(storage)


def test_parse_newegg_search_skips_systems_and_refurb():
    payload = {
        "Products": [
            {
                "ItemCell": {
                    "Item": "14-930-131",
                    "FinalPrice": 249.99,
                    "NewImage": {"ImageName": "14-930-131-07.jpg"},
                    "Description": {"Title": "ASRock Challenger Arc B580 12GB Graphics Card"},
                    "Feature": {"IsRefurbished": False},
                }
            },
            {
                "ItemCell": {
                    "Item": "83-100-174",
                    "FinalPrice": 949.99,
                    "NewImage": {"ImageName": "83-100-174-05.png"},
                    "Description": {"Title": "Thermaltake Gaming Desktop (Intel Core i5-14400F, Intel Arc B580 12GB)"},
                }
            },
            {
                "ItemCell": {
                    "Item": "N82E168000001",
                    "FinalPrice": 199.99,
                    "NewImage": {"ImageName": "refurb.jpg"},
                    "Description": {"Title": "Refurbished ASRock Arc B580"},
                    "Feature": {"IsRefurbished": True},
                }
            },
        ]
    }
    text = "noise<script>window.__initialState__ = " + json.dumps(payload) + ";</script>"
    rows = gi.parse_newegg_search(text)
    assert len(rows) == 2
    assert rows[0]["title"].startswith("ASRock Challenger")
    assert rows[0]["image_url"].endswith("/14-930-131-07.jpg")
    assert rows[0]["page_url"] == "https://www.newegg.com/p/14-930-131"
    part = {"name": "Intel Arc B580", "cat": "gpu"}
    kept = [gi._candidate(part, row["title"], row["image_url"], row["page_url"], row["source"])
            for row in rows]
    assert len([item for item in kept if item]) == 1


def test_parse_amazon_search_and_upscale():
    html = """
    <div data-component-type="s-search-result" data-asin="B0TEST1234">
      <img class="s-image" src="https://m.media-amazon.com/images/I/61abc._AC_UY218_.jpg"
           alt="Samsung 990 PRO 2TB NVMe SSD">
      <span class="a-price"><span class="a-offscreen">$149.99</span></span>
    </div>
    """
    rows = gi.parse_amazon_search(html)
    assert len(rows) == 1
    assert rows[0]["image_url"] == "https://m.media-amazon.com/images/I/61abc.jpg"
    assert rows[0]["page_url"] == "https://www.amazon.com/dp/B0TEST1234"
    assert rows[0]["price"] == 149.99


def test_extract_page_images_filters_logos(monkeypatch):
    monkeypatch.setattr(
        gi.url_guard, "public_http_url",
        lambda value, **kwargs: value if str(value).startswith(("http://", "https://")) else None,
    )
    html = """
    <meta property="og:image" content="https://cdn.example.test/990-pro.jpg">
    <meta name="twitter:image" content="https://cdn.example.test/logo.png">
    <script type="application/ld+json">
      {"@type":"Product","image":["/gallery/990-pro-2.jpg"]}
    </script>
    """
    urls = gi.extract_page_images(html, "https://shop.example.test/product/990")
    assert "https://cdn.example.test/990-pro.jpg" in urls
    assert "https://shop.example.test/gallery/990-pro-2.jpg" in urls
    assert not any("logo" in url for url in urls)


def test_match_confidence_is_conservative():
    assert gi.match_confidence("Intel Arc B580", "ASRock Challenger Arc B580 12GB") == "high"
    assert gi.match_confidence("Corsair RM850x", "Corsair RM850e 850W") is None
    assert gi.match_confidence("Samsung 990 PRO 2TB", "Samsung 990 PRO 4TB") is None
    assert gi.match_confidence(
        "Lian Li Lancool 216",
        "LIAN LI LANCOOL 216RX Black Steel ATX Mid Tower Computer Case",
    ) == "medium"
    assert gi.match_confidence(
        "ASRock PRO Series PRO-850G 850 W ATX 3.1 Compatible 80 PLUS GOLD Certified Power Supply",
        "ASRock PRO Series PRO-850G 850 W Power Supply",
        "psu",
    ) == "medium"
    assert gi.match_confidence(
        "PNY XLR8 Gaming MAKO 32 GB",
        "PNY XLR8 Gaming 32GB (2 x 16GB) DDR4 SO-DIMM Laptop Memory",
        "memory",
    ) is None


def test_gaming_desktop_memory_is_not_a_prebuilt():
    part = {"name": "V-Color Manta XSky RGB 32 GB", "cat": "memory"}
    candidate = gi._candidate(
        part,
        "V-COLOR Manta XSky DDR5 32GB (2x16GB) 6400MHz RGB Gaming Desktop Upgrade Memory",
        "https://c1.neweggimages.com/ProductImageCompressAll1280/example.jpg",
        "https://www.newegg.com/p/example",
        "Newegg",
    )
    assert candidate and candidate["confidence"] == "high"


def test_rank_candidates_dedupes_and_numbers():
    candidates = [
        {"title": "a", "image_url": "https://m.media-amazon.com/images/I/61abc._AC_UL320_.jpg",
         "page_url": "https://amazon.com/dp/1", "source": "Amazon", "confidence": "medium"},
        {"title": "b", "image_url": "https://m.media-amazon.com/images/I/61abc.jpg",
         "page_url": "https://amazon.com/dp/2", "source": "Amazon", "confidence": "high"},
        {"title": "c", "image_url": "https://cdn.example.test/b580.jpg",
         "page_url": "https://newegg.com/p/x", "source": "Newegg", "confidence": "high"},
    ]
    ranked = gi.rank_candidates(candidates, 10)
    assert [c["id"] for c in ranked] == ["c01", "c02"]
    assert ranked[0]["title"] in ("b", "c")


class FakeResponse:
    def __init__(self, data, ctype="image/png", status=200):
        self.data = data
        self.headers = {"Content-Type": ctype}
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)

    def iter_content(self, size):
        for start in range(0, len(self.data), size):
            yield self.data[start:start + size]


class FakeSession:
    def __init__(self, response):
        self.response = response

    def get(self, *args, **kwargs):
        return self.response


def test_save_thumbnail_writes_review_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(
        gi.url_guard, "public_http_url",
        lambda value, **kwargs: value if str(value).startswith(("http://", "https://")) else None,
    )
    buffer = io.BytesIO()
    Image.new("RGB", (900, 600), (40, 80, 120)).save(buffer, "PNG")
    candidate = {
        "id": "c01",
        "image_url": "https://cdn.example.test/part.png",
        "page_url": "https://shop.example.test/p/1",
        "confidence": "high",
    }
    saved = gi.save_thumbnail(FakeSession(FakeResponse(buffer.getvalue())), candidate, str(tmp_path))
    assert saved and os.path.exists(saved)
    with Image.open(saved) as image:
        assert image.width <= 460 and image.height <= 460
    assert candidate["width"] == 900
    assert candidate["bytes"] > 1000


def test_write_review_escapes_untrusted_text(tmp_path, monkeypatch):
    monkeypatch.setattr(gi, "CANDIDATE_ROOT", str(tmp_path / "candidates"))
    monkeypatch.setattr(gi, "REVIEW_PATH", str(tmp_path / "review.html"))
    meta = {
        "part": {"name": "Part <script>alert(1)</script>", "cat": "gpu", "slug": "part",
                 "brand": "Test", "price": 99.0, "query": "Test GPU graphics card"},
        "candidates": [{
            "id": "c01", "image_url": "https://cdn.example.test/a.jpg",
            "page_url": "https://shop.example.test/a", "title": "Part <b>photo</b>",
            "source": "Test", "confidence": "high", "width": 400, "height": 300,
        }],
    }
    path = gi.write_review([meta])
    text = open(path, encoding="utf-8").read()
    assert "Part &lt;script&gt;alert(1)&lt;/script&gt;" in text
    assert "Part <script>alert(1)</script>" not in text
    assert "Download verified_images.csv" in text
    assert "c01.jpg" in text
