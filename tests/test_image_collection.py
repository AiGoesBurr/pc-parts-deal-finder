import io
import json
import os
import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import images
from scripts import (collect_images, collect_inbox, promote_case_images,
                     promote_gpu_images, promote_memory_images,
                     promote_motherboard_images, promote_psu_images,
                     promote_storage_images)


def image_bytes(size=(400, 400), color=(200, 30, 30), fmt="PNG"):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format=fmt)
    return buffer.getvalue()


def test_case_form_color_and_model_tokens():
    name = "Fractal Design Define 7 Black ATX Mid Tower Computer Case"
    assert promote_case_images.form_of(name) == "ATX"
    assert promote_case_images.color_of(name) == "black"
    tokens = promote_case_images.model_tokens(name, "fractal")
    assert "define" in tokens and "7" in tokens
    assert promote_case_images.form_of("Corsair 4000D Airflow White ATX Mid Tower") == "ATX"


def test_motherboard_socket_form_and_tokens():
    assert promote_motherboard_images.brand_of("ASUS PRIME B650M-A WIFI") == "asus"
    assert promote_motherboard_images.socket_of("ASUS PRIME B650M-A AM5") == "AM5"
    assert promote_motherboard_images.form_of("ASUS PRIME B650M-A Micro ATX") == "MATX"
    tokens = promote_motherboard_images.model_tokens("ASUS PRIME B650M-A", "asus")
    assert "prime" in tokens and "b650m" in tokens and "a" in tokens


def test_memory_kit_speed_and_tokens():
    name = "CORSAIR Vengeance 32GB (2 x 16GB) DDR5 6000 (PC5 48000) CL30 Desktop Memory"
    assert promote_memory_images.kit_info(name) == (32, 2, 16)
    assert promote_memory_images.ddr_type(name) == "DDR5"
    assert promote_memory_images.speed_ghz(name) == 6.0
    assert promote_memory_images.cas_latency(name) == 30
    tokens = promote_memory_images.model_tokens(name, 32, "corsair")
    assert "vengeance" in tokens
    assert "32gb" not in tokens and "16gb" not in tokens


def test_storage_capacity_and_model_tokens():
    assert promote_storage_images.capacity_gb("Samsung 970 EVO Plus 2TB") == 2000
    assert promote_storage_images.capacity_gb("Kingston KC600 512 GB") == 512
    tokens = promote_storage_images.model_tokens("Samsung 750 EVO", 250, "samsung")
    assert "750" in tokens and "evo" in tokens
    assert promote_storage_images.storage_type("Seagate 4TB Hard Drive") == "HDD"
    assert promote_storage_images.storage_type("Samsung 990 PRO 2TB NVMe") == "SSD"
    assert promote_storage_images.interface_type("Samsung 990 PRO M.2 NVMe") == "M2"
    assert promote_storage_images.form_type("Samsung 990 PRO M.2 2280") == "M2-2280"


def test_psu_brand_wattage_and_model_tokens():
    assert promote_psu_images.brand_of("be quiet! Pure Power 13 M 1000W") == "bequiet"
    assert promote_psu_images.brand_of("XPG Core Reactor II 850W") == "adata"
    assert promote_psu_images.wattage("Corsair RM850x 850W") == 850
    assert promote_psu_images.wattage_consistent("Corsair RM850x 850W", 850)
    assert not promote_psu_images.wattage_consistent("Antec GSK850 V2 750W", 750)
    assert "rm850x" in promote_psu_images.model_tokens("Corsair RM850x", 850, "corsair")


def test_gpu_variant_keys_keep_ti_super_and_memory():
    assert promote_gpu_images.gpu_variant_key("GeForce RTX 4070 Ti SUPER") == "rtx4070tisuper"
    assert promote_gpu_images.gpu_variant_key("GeForce RTX 4070 Ti") == "rtx4070ti"
    assert promote_gpu_images.gpu_variant_key("GeForce RTX 4090 D") == "rtx4090d"
    assert promote_gpu_images.gpu_variant_key("Radeon RX 7900 XTX") == "rx7900xtx"
    assert promote_gpu_images.gpu_variant_key("Intel Arc B580") == "arcb580"
    assert promote_gpu_images.gpu_variant_key("RTX 5070 Laptop GPU") is None
    assert promote_gpu_images.memory_gb("GeForce RTX 3060 12GB") == 12
    assert promote_gpu_images.memory_gb("Radeon RX 7900 XTX 24 GB") == 24


def test_infer_label_for_common_categories():
    cases = [
        ("AMD Ryzen 7 9800X3D Desktop Processor", "cpu"),
        ("Corsair Vengeance 32GB DDR5 6000 Memory Kit", "memory"),
        ("ASUS B650E-F Gaming WiFi AM5 Motherboard", "motherboard"),
        ("NVIDIA GeForce RTX 5070 Ti Graphics Card", "gpu"),
        ("Lian Li Lancool 216 Mid-Tower Chassis", "case"),
        ("Corsair RM850x 850W Power Supply 80+ Gold", "psu"),
        ("Samsung 990 PRO 2TB NVMe SSD", "storage"),
        ("Samsung T9 Portable SSD 1TB External Drive", "external"),
    ]
    for name, expected in cases:
        assert collect_inbox.infer_label([{"name": name}]) == expected


def test_read_csv_rows_accepts_collector_headers(tmp_path):
    path = tmp_path / "images_newegg_product_20261130-120000.csv"
    path.write_text(
        "name,image_url,source_page,source,kind,position,collected_at\n"
        '"Intel Arc B580","https://cdn.example/arc.jpg","https://newegg.com/p/arc","Newegg","product",1,"now"\n',
        encoding="utf-8",
    )
    rows = collect_images.read_csv_rows([str(path)])
    assert rows == [{
        "name": "Intel Arc B580",
        "image_url": "https://cdn.example/arc.jpg",
        "source": "Newegg",
        "source_page": "https://newegg.com/p/arc",
        "position": 1,
        "csv": str(path),
    }]


def test_collect_downloads_dedupes_and_rejects_small_images(tmp_path):
    red = image_bytes()
    blue = image_bytes(color=(30, 30, 200), fmt="JPEG")
    tiny = image_bytes(size=(60, 60))
    rows = [
        {"name": "Intel Arc B580", "image_url": "https://cdn.example/arc-1.jpg",
         "source": "Newegg", "source_page": "https://newegg.com/p/arc", "position": 1},
        {"name": "intel arc b580", "image_url": "https://cdn.example/arc-copy.jpg",
         "source": "Newegg", "source_page": "https://newegg.com/p/arc", "position": 2},
        {"name": "Intel Arc B580", "image_url": "https://cdn.example/arc-tiny.jpg",
         "source": "Newegg", "source_page": "https://newegg.com/p/arc", "position": 3},
        {"name": "Corsair RM850x", "image_url": "https://cdn.example/rm850x.jpg",
         "source": "Amazon", "source_page": "https://amazon.com/dp/x", "position": 1},
    ]
    payloads = {
        "https://cdn.example/arc-1.jpg": red,
        "https://cdn.example/arc-copy.jpg": red,
        "https://cdn.example/arc-tiny.jpg": tiny,
        "https://cdn.example/rm850x.jpg": blue,
    }
    calls = []

    def fetch(url, referer=""):
        calls.append((url, referer))
        return payloads[url]

    result = collect_images.collect(rows, tmp_path / "candidates", fetch=fetch, log=lambda *_: None)

    assert len(result) == 2
    assert {entry["name"] for entry in result} == {"Intel Arc B580", "Corsair RM850x"}
    assert all((tmp_path / "candidates" / entry["file"]).exists() for entry in result)
    assert (tmp_path / "candidates" / "manifest.csv").exists()
    review = (tmp_path / "candidates" / "review.html").read_text(encoding="utf-8")
    assert "Intel Arc B580" in review
    assert "Corsair RM850x" in review
    assert calls[0][1] == "https://newegg.com/p/arc"
    # The duplicate and the undersized image were both rejected without saving.
    assert not any(entry["image_url"].endswith(("arc-copy.jpg", "arc-tiny.jpg")) for entry in result)


def test_same_photo_can_be_reused_for_different_products(tmp_path):
    rows = [
        {"name": "ASUS PRIME RTX 5070 Ti OC", "image_url": "https://cdn.example/asus.jpg",
         "source": "Newegg", "source_page": "https://newegg.com/p/a", "position": 1},
        {"name": "ASUS PRIME RTX 5070 Ti", "image_url": "https://cdn.example/asus.jpg",
         "source": "Newegg", "source_page": "https://newegg.com/p/b", "position": 1},
    ]
    result = collect_images.collect(
        rows, tmp_path / "candidates",
        fetch=lambda url, referer="": image_bytes(), log=lambda *_: None,
    )
    assert len(result) == 2
    assert len({entry["file"] for entry in result}) == 2


def test_wide_product_photo_is_accepted(tmp_path):
    destination = tmp_path / "wide.jpg"
    width, height = collect_images.save_candidate(
        image_bytes(size=(600, 180)), destination, min_px=300,
    )
    assert (width, height) == (600, 180)
    assert destination.exists()


def test_promote_copies_image_and_updates_verified_json(tmp_path, monkeypatch):
    candidate = tmp_path / "candidate.jpg"
    candidate.write_bytes(image_bytes(color=(20, 120, 20), fmt="JPEG"))
    verified = tmp_path / "verified_images.json"
    static = tmp_path / "static"
    monkeypatch.setattr(images, "VERIFIED_PATH", str(verified))
    monkeypatch.setattr(images, "_verified", None)

    result = collect_images.promote(
        "Intel Arc B580", candidate, verified_path=verified, static_dir=static,
        source="Newegg", source_page="https://newegg.com/p/arc",
    )

    assert result["url"].startswith("/static/img/parts/")
    assert (static / Path(result["url"]).name).exists()
    payload = json.loads(verified.read_text(encoding="utf-8"))
    entry = payload["images"]["intel arc b580"]
    assert entry["url"] == result["url"]
    assert entry["source"] == "Newegg"
    assert images.verified_image_url("Intel Arc B580") == result["url"]
    assert images.find_photo("Intel Arc B580") == result["url"]


def test_promote_review_only_imports_checked_rows(tmp_path):
    candidate = tmp_path / "candidate.jpg"
    candidate.write_bytes(image_bytes(fmt="JPEG"))
    review = tmp_path / "review.csv"
    review.write_text(
        "name,file,source,source_page,verified\n"
        f'"Intel Arc B580","{candidate}","Newegg","https://newegg.com/p/arc",yes\n'
        f'"Corsair RM850x","{candidate}","Amazon","https://amazon.com/dp/x",\n',
        encoding="utf-8",
    )
    verified = tmp_path / "verified.json"
    static = tmp_path / "static"

    promoted = collect_images.promote_review(
        review, verified_path=verified, static_dir=static,
    )

    assert [item["name"] for item in promoted] == ["Intel Arc B580"]
    payload = json.loads(verified.read_text(encoding="utf-8"))
    assert list(payload["images"]) == ["intel arc b580"]
    assert payload["images"]["intel arc b580"]["source"] == "Newegg"
    assert payload["images"]["intel arc b580"]["source_page"] == "https://newegg.com/p/arc"
