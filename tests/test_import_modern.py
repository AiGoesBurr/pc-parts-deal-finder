import csv
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import scripts.import_modern_parts as imp
import scripts.import_newegg as ne
from cache import _merge_modern_parts, _apply_price_overrides


def test_refresh_price_metadata_clears_stale_retail_link():
    old = {
        "price": 100.0,
        "link": "https://www.newegg.com/p/old",
        "price_source": "Newegg",
        "price_link": "https://www.newegg.com/p/old",
        "price_updated": "2027-01-01T00:00:00+00:00",
    }
    imp._refresh_price_metadata(old, {
        "price": 120.0,
        "source": "PCPartPicker (manual export)",
        "source_url": "https://pcpartpicker.com",
    })
    assert old["price_source"] == "PCPartPicker (manual export)"
    assert "price_link" not in old
    assert "link" not in old
    assert old["price_updated"] != "2027-01-01T00:00:00+00:00"


def test_parse_storage_template():
    row = {
        "category": "storage", "name": "Samsung 990 Pro 1TB", "brand": "Samsung",
        "price": "99.99", "capacity_gb": "1000", "storage_type": "SSD",
        "interface": "M.2 (M)", "form_factor": "M.2-2280",
    }
    r = imp.parse_storage(row)
    assert r["category"] == "storage"
    assert r["name"] == "Samsung 990 Pro 1TB"
    assert r["price"] == 99.99
    assert r["capacity_gb"] == 1000
    assert r["interface"] == "M.2 (M)"
    assert r["storage_type"] == "SSD"
    assert r["price_per_gb"] == 0.1
    assert r["value"] == 10.0


def test_parse_storage_export():
    row = {
        "Name": "WD Black SN850X 2TB", "Price": "$149.99", "Capacity": "2 TB",
        "Type": "SSD", "Interface": "M.2 (M)", "Form Factor": "M.2-2280",
    }
    r = imp.parse_storage(row)
    assert r["capacity_gb"] == 2000
    assert r["price"] == 149.99
    assert r["price_per_gb"] == 0.075
    assert r["brand"] == "WD"


def test_parse_storage_infers_interface_and_type():
    sata = imp.parse_storage({
        "Name": 'Samsung 840 EVO 250GB 2.5" TLC Internal Solid State Drive',
        "Price": "39.99",
    })
    assert sata["interface"] == "SATA 6 Gb/s"
    assert sata["storage_type"] == "SSD"
    assert sata["form_factor"] == '2.5"'

    pcie = imp.parse_storage({"Name": "Biwin PCI-e Gen 4 2TB", "Price": "99.99"})
    assert pcie["interface"] == "M.2 (M)"
    assert pcie["storage_type"] == "SSD"


def test_parse_pcpp_case():
    r = imp.parse_case({
        "Name": "Montech XR", "Type": "ATX Mid Tower", "Color": "Black",
        "Power Supply": "None", "Side Panel": "Tempered Glass",
        "External Volume": "45.0 L", 'Internal 3.5" Bays': "2", "Price": "$69.98",
    })
    assert r["category"] == "case"
    assert r["form_factor"] == "ATX Mid Tower"
    assert r["color"] == "Black"
    assert r["side_panel"] == "Tempered Glass"
    assert r["internal_bays"] == "2"
    assert r["psu_wattage"] is None
    assert r["value"] == round(1.0 / 69.98, 4)


def test_parse_pcpp_psu_form_factor():
    r = imp.parse_psu({
        "Name": "MSI MAG A750GL PCIE5", "Type": "ATX", "Efficiency Rating": "80+ Gold",
        "Wattage": "750 W", "Modular": "Full", "Price": "$84.81",
    })
    assert r["wattage"] == 750
    assert r["efficiency"] == "80+ Gold"
    assert r["modular"] == "Full"
    assert r["form_factor"] == "ATX"

    r2 = imp.parse_psu({
        "Name": "Small SFX Unit ATX 3.1", "Type": "SFX", "Efficiency Rating": "80+ Platinum",
        "Wattage": "750 W", "Modular": "Full", "Price": "$120",
    })
    assert r2["form_factor"] == "SFX"
    assert r2["atx_version"] == "3.1"


def test_num_handles_commas():
    assert imp._num("$1,299.99") == 1299.99
    assert imp._num("1,000 W") == 1000


def test_parse_memory_and_board_templates():
    mem = imp.parse_mem_template({
        "category": "memory", "name": "Corsair Vengeance 32GB", "brand": "Corsair",
        "module_type": "DDR5", "modules": "2", "module_size_gb": "16",
        "capacity_gb": "32", "speed_ghz": "6.0", "price": "109.99",
    })
    assert mem["module_type"] == "DDR5"
    assert mem["modules"] == 2
    assert mem["capacity_gb"] == 32
    assert mem["speed_ghz"] == 6.0
    assert mem["price_per_gb"] == round(109.99 / 32, 4)

    mb = imp.parse_mb_template({
        "category": "motherboard", "name": "ASUS X870", "brand": "ASUS",
        "socket": "AM5", "form_factor": "ATX", "ram_slots": "4",
        "max_ram_gb": "192", "price": "249.99",
    })
    assert mb["socket"] == "AM5"
    assert mb["ram_slots"] == 4
    assert mb["max_ram_gb"] == 192
    assert mb["value"] == round(1.0 / 249.99, 4)


def test_parse_psu_template():
    row = {
        "category": "psu", "name": "Corsair RM850x (2024)", "brand": "Corsair",
        "price": "119.99", "wattage": "850", "efficiency": "Gold",
        "modular": "Fully Modular", "form_factor": "ATX", "atx_version": "ATX 3.1",
    }
    r = imp.parse_psu(row)
    assert r["category"] == "psu"
    assert r["name"] == "Corsair RM850x (2024)"
    assert r["wattage"] == 850
    assert r["efficiency"] == "80+ Gold"
    assert r["modular"] == "Full"
    assert r["atx_version"] == "3.1"
    assert r["price_per_watt"] == round(119.99 / 850, 4)
    assert r["value"] == round(850 / 119.99, 4)


def test_example_rows_are_skipped():
    assert imp.parse_storage({"name": "Example 1TB NVMe SSD", "price": "99.99"}) is None
    assert imp.parse_psu({"name": "Example 850W Gold PSU", "price": "99.99"}) is None


def test_templates_contain_only_examples():
    root = os.path.dirname(os.path.dirname(__file__))
    for path, parser in (
        ("modern_memory.template.csv", imp.parse_mem_template),
        ("modern_motherboards.template.csv", imp.parse_mb_template),
        ("modern_storage.template.csv", imp.parse_storage),
        ("modern_psu.template.csv", imp.parse_psu),
    ):
        with open(os.path.join(root, path), newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        assert rows
        assert all(parser(r) is None for r in rows)


def test_import_merges_storage_and_psu(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "cache_us.json").write_text(
        json.dumps({
            "storage": [{
                "category": "storage", "name": "Existing Newegg SSD",
                "capacity_gb": 1000, "price": 80.0, "source": "Newegg",
            }],
            "psu": [],
        }), encoding="utf-8")
    (tmp_path / "datasets").mkdir()
    monkeypatch.setattr(imp, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(imp, "DATASETS_DIR", str(tmp_path / "datasets"))

    csv_path = tmp_path / "parts.csv"
    csv_path.write_text(
        "category,name,brand,price,capacity_gb,storage_type,interface,form_factor,wattage,efficiency,modular\n"
        "storage,Samsung 990 Pro 1TB,Samsung,99.99,1000,SSD,M.2 (M),M.2-2280,,,\n"
        "psu,Corsair RM850x (2024),Corsair,119.99,,,,,850,80+ Gold,Full\n",
        encoding="utf-8",
    )
    imp.main([str(csv_path)])

    cache = json.loads((data_dir / "cache_us.json").read_text(encoding="utf-8"))
    assert [r["name"] for r in cache["storage"]] == ["Existing Newegg SSD", "Samsung 990 Pro 1TB"]
    assert cache["psu"][0]["name"] == "Corsair RM850x (2024)"
    assert cache["storage"][1]["value"] == 10.0

    mp = json.loads((tmp_path / "datasets" / "modern_parts.json").read_text(encoding="utf-8"))
    assert {r["name"] for r in mp["storage"]} == {"Existing Newegg SSD", "Samsung 990 Pro 1TB"}
    assert mp["psu"][0]["name"] == "Corsair RM850x (2024)"


def test_merge_modern_parts_replaces_by_capacity_and_wattage():
    payload = {
        "storage": [
            {"name": "Crucial P5", "capacity_gb": 500.0, "price": 50.0, "source": "mirror"},
            {"name": "Crucial P5", "capacity_gb": 1000.0, "price": 90.0, "source": "mirror"},
        ],
        "psu": [
            {"name": "NZXT C", "wattage": 650, "price": 100.0, "source": "mirror"},
            {"name": "NZXT C", "wattage": 850, "price": 130.0, "source": "mirror"},
        ],
    }
    mp = {
        "storage": [
            {"name": "Crucial P5", "capacity_gb": 1000, "price": 120.0, "source": "manual"},
        ],
        "psu": [
            {"name": "NZXT C", "wattage": 850, "price": 120.0, "source": "manual"},
        ],
    }
    _merge_modern_parts(payload, mp)

    assert payload["storage"][0]["price"] == 50.0
    assert payload["storage"][1]["price"] == 120.0
    assert payload["storage"][1]["source"] == "manual"
    assert payload["psu"][0]["price"] == 100.0
    assert payload["psu"][1]["price"] == 120.0
    assert payload["psu"][1]["source"] == "manual"


def test_merge_modern_parts_appends_new_rows():
    payload = {"storage": [{"name": "Old Drive", "capacity_gb": 500}]}
    mp = {"storage": [{"name": "Samsung 990 Pro", "capacity_gb": 1000}]}
    _merge_modern_parts(payload, mp)
    assert [r["name"] for r in payload["storage"]] == ["Old Drive", "Samsung 990 Pro"]


def test_apply_price_overrides():
    payload = {
        "cpus": [{"name": "AMD Ryzen 7 9800X3D", "price": 400.0, "mark": 30000}],
        "gpus": [{"name": "GeForce RTX 5070 Ti", "price": 1000.0, "score": 25000}],
    }
    mp = {
        "cpu_prices": [{"key": "ryzen79800x3d", "price": 439.99, "link": "cpu"}],
        "gpu_prices": [{"key": "rtx5070ti", "price": 1399.99, "link": "gpu"}],
    }
    _apply_price_overrides(payload, mp)

    cpu = payload["cpus"][0]
    assert cpu["price"] == 439.99
    assert cpu["value"] == round(30000 / 439.99, 2)
    assert cpu["price_source"] == "Newegg"
    assert cpu["price_link"] == "cpu"

    gpu = payload["gpus"][0]
    assert gpu["price"] == 1399.99
    assert gpu["value"] == round(25000 / 1399.99, 2)
    assert gpu["price_source"] == "Newegg"


def test_apply_price_overrides_prefers_lower_pcpp_price():
    payload = {
        "cpus": [{"name": "AMD Ryzen 7 9800X3D", "price": 500.0, "mark": 30000}],
    }
    mp = {
        "cpu_prices": [{"key": "ryzen79800x3d", "price": 439.99, "source": "Newegg"}],
        "pcpp_cpu_prices": [{"key": "ryzen79800x3d", "price": 369.99, "source": "PCPartPicker"}],
    }
    _apply_price_overrides(payload, mp)
    cpu = payload["cpus"][0]
    assert cpu["price"] == 369.99
    assert cpu["price_source"] == "PCPartPicker"
    assert cpu["value"] == round(30000 / 369.99, 2)


def test_apply_price_overrides_prefers_lower_pcpp_gpu():
    payload = {
        "gpus": [{"name": "Radeon RX 9070 XT", "price": 1200.0, "score": 30000}],
    }
    mp = {
        "gpu_prices": [{"key": "rx9070xt", "vram_gb": 16, "price": 1100.0, "source": "Newegg"}],
        "pcpp_gpu_prices": [{"key": "rx9070xt", "vram_gb": 16, "price": 1034.99,
                             "source": "PCPartPicker"}],
    }
    _apply_price_overrides(payload, mp)
    gpu = payload["gpus"][0]
    assert gpu["price"] == 1034.99
    assert gpu["price_source"] == "PCPartPicker"
    assert gpu["value"] == round(30000 / 1034.99, 2)


def test_apply_price_overrides_matches_vram():
    payload = {
        "gpus": [
            {"name": "GeForce RTX 5060 Ti 8GB", "price": 500.0, "score": 20000},
            {"name": "GeForce RTX 5060 Ti 16GB", "price": 600.0, "score": 22000},
        ],
    }
    mp = {
        "gpu_prices": [
            {"key": "rtx5060ti", "vram_gb": 8, "price": 519.99},
            {"key": "rtx5060ti", "vram_gb": 16, "price": 699.99},
        ],
    }
    _apply_price_overrides(payload, mp)
    assert payload["gpus"][0]["price"] == 519.99
    assert payload["gpus"][1]["price"] == 699.99
    assert payload["gpus"][0]["price_source"] == "Newegg"
    assert payload["gpus"][1]["price_source"] == "Newegg"


def test_newegg_storage_import(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "cache_us.json").write_text(
        json.dumps({"storage": []}), encoding="utf-8")
    (tmp_path / "datasets").mkdir()
    monkeypatch.setattr(ne, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(ne, "ROOT", str(tmp_path))

    csv_path = tmp_path / "newegg_products.csv"
    csv_path.write_text(
        '"Name","Price","Rating","Promo","Link"\n'
        '"Samsung 990 PRO 2TB SSD, PCIe Gen4 M.2 2280, NVMe 2.0",'
        '"384.99","(863)","","https://example.com/990pro"\n',
        encoding="utf-8",
    )
    ne.main([str(csv_path)])

    cache = json.loads((data_dir / "cache_us.json").read_text(encoding="utf-8"))
    row = cache["storage"][0]
    assert row["source"] == "Newegg"
    assert row["brand"] == "Samsung"
    assert row["capacity_gb"] == 2000
    assert row["interface"] == "M.2 (M)"
    assert row["storage_type"] == "SSD"
    assert row["link"] == "https://example.com/990pro"
    assert row["price_per_gb"] == round(384.99 / 2000, 4)

    mp = json.loads((tmp_path / "datasets" / "modern_parts.json").read_text(encoding="utf-8"))
    assert mp["storage"][0]["name"].startswith("Samsung 990 PRO 2TB")


def test_refresh_updates_only_matching_capacity(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "cache_us.json").write_text(json.dumps({
        "storage": [
            {"name": "Crucial P5", "capacity_gb": 500, "price": 50.0},
            {"name": "Crucial P5", "capacity_gb": 1000, "price": 90.0},
        ],
        "psu": [],
    }), encoding="utf-8")
    (tmp_path / "datasets").mkdir()
    monkeypatch.setattr(imp, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(imp, "DATASETS_DIR", str(tmp_path / "datasets"))

    csv_path = tmp_path / "parts.csv"
    csv_path.write_text(
        "category,name,brand,price,capacity_gb,storage_type,interface,form_factor\n"
        "storage,Crucial P5,Crucial,120,1000,SSD,M.2 (M),M.2-2280\n",
        encoding="utf-8",
    )
    imp.main([str(csv_path)], refresh_prices=True)

    rows = json.loads((data_dir / "cache_us.json").read_text(encoding="utf-8"))["storage"]
    assert rows[0]["price"] == 50.0
    assert rows[1]["price"] == 120
    assert rows[1]["price_per_gb"] == 0.12
    assert rows[1]["source"] == "PCPartPicker (manual export)"
