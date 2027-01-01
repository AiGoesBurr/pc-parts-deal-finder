from datetime import datetime, timedelta, timezone

import newegg_quote
from scripts import update_catalog_prices as update


def test_newegg_quote_rejects_mismatched_gpu_vram():
    product_8gb = {
        "WebDescription": "GIGABYTE GeForce RTX 5060 Ti 8GB GDDR7 Graphics Card",
        "Price": {"FinalPrice": 520},
    }
    product_16gb = {
        "WebDescription": "GIGABYTE GeForce RTX 5060 Ti 16GB GDDR7 Graphics Card",
        "Price": {"FinalPrice": 800},
    }
    assert newegg_quote._matches("gpu", "GeForce RTX 5060 Ti 8GB", product_8gb)
    assert not newegg_quote._matches("gpu", "GeForce RTX 5060 Ti 8GB", product_16gb)
    assert newegg_quote._matches("gpu", "GeForce RTX 5060 Ti 16GB", product_16gb)


def test_plan_targets_skips_ambiguous_gpu_variants_and_dedupes_cpus():
    cache = {
        "cpus": [
            {"name": "AMD Ryzen 7 9800X3D", "price": 400, "mark": 36000},
            {"name": "AMD Ryzen 7 9800X3D", "price": 350, "mark": 35000},
            {"name": "Intel Core i5-14400", "price": 170, "mark": 23000},
        ],
        "gpus": [
            {"name": "GeForce RTX 5070", "price": 900, "score": 22000, "vram_gb": None},
            {"name": "GeForce RTX 5060 Ti 8GB", "price": 520, "score": 18000},
            {"name": "GeForce RTX 5060 Ti 16GB", "price": 800, "score": 19000},
            {"name": "GeForce RTX 5090 Laptop GPU", "price": 3000, "score": 40000},
        ],
    }
    modern = {
        "gpu_prices": [
            {"key": "rtx5070", "vram_gb": 12, "price": 1000},
            {"key": "rtx5060ti", "vram_gb": 8, "price": 500},
            {"key": "rtx5060ti", "vram_gb": 16, "price": 800},
        ],
        "pcpp_gpu_prices": [{"key": "rtx5070", "vram_gb": None, "price": 950}],
    }
    targets = update._plan_targets(cache, modern)
    cpu_keys = [t["key"] for t in targets if t["category"] == "cpu"]
    assert sorted(cpu_keys) == ["i5-14400", "ryzen79800x3d"]
    gpu_targets = {(t["key"], t["vram_gb"], t["query"]) for t in targets if t["category"] == "gpu"}
    assert gpu_targets == {
        ("rtx5070", 12, "GeForce RTX 5070 12GB"),
        ("rtx5060ti", 8, "GeForce RTX 5060 Ti 8GB"),
        ("rtx5060ti", 16, "GeForce RTX 5060 Ti 16GB"),
    }


def test_apply_updates_replaces_stale_overrides_and_keeps_others():
    modern = {
        "cpu_prices": [
            {"key": "ryzen55600", "price": 120, "source": "Newegg"},
            {"key": "othercpu", "price": 50, "source": "Newegg"},
        ],
        "pcpp_cpu_prices": [
            {"key": "ryzen55600", "price": 110, "source": "PCPartPicker"},
        ],
        "gpu_prices": [
            {"key": "rtx5070", "vram_gb": 12, "price": 1249, "source": "Newegg"},
            {"key": "rtx5070", "vram_gb": 12, "price": 1100, "source": "Newegg"},
            {"key": "rtx5060ti", "vram_gb": 16, "price": 800, "source": "Newegg"},
        ],
        "pcpp_gpu_prices": [
            {"key": "rtx5070", "vram_gb": None, "price": 1000, "source": "PCPartPicker"},
            {"key": "rtx5060ti", "vram_gb": 8, "price": 500, "source": "PCPartPicker"},
        ],
    }
    updates = [
        {"category": "cpu", "key": "ryzen55600", "vram_gb": None, "price": 155.0,
         "description": "AMD Ryzen 5 5600", "url": "https://www.newegg.com/p/1"},
        {"category": "gpu", "key": "rtx5070", "vram_gb": 12, "price": 909.99,
         "description": "GeForce RTX 5070 12GB", "url": "https://www.newegg.com/p/2"},
    ]
    updated = update._apply_updates(modern, updates, "2027-01-01T00:00:00+00:00")
    assert [r["key"] for r in updated["cpu_prices"]] == ["othercpu", "ryzen55600"]
    assert updated["cpu_prices"][-1]["price"] == 155.0
    assert updated["cpu_prices"][-1]["updated"] == "2027-01-01T00:00:00+00:00"
    assert updated["pcpp_cpu_prices"] == []
    # The stale 12GB duplicate and legacy None override are removed; the
    # unrelated RTX 5060 Ti 16GB/8GB override entries remain.
    assert [r["key"] for r in updated["gpu_prices"]] == ["rtx5060ti", "rtx5070"]
    assert updated["gpu_prices"][-1]["price"] == 909.99
    assert updated["gpu_prices"][-1]["vram_gb"] == 12
    assert [r["key"] for r in updated["pcpp_gpu_prices"]] == ["rtx5060ti"]
    # Original object was not mutated.
    assert len(modern["cpu_prices"]) == 2


def test_validate_update_rejects_implausible_jumps():
    target = {"category": "cpu", "key": "x", "vram_gb": None,
              "query": "CPU", "current_price": 100.0}
    assert update._validate_update({"status": "matched", "target": target, "price": 120.0}) is None
    assert "jump" in update._validate_update(
        {"status": "matched", "target": target, "price": 1000.0}
    )
    assert "drop" in update._validate_update(
        {"status": "matched", "target": target, "price": 10.0}
    )
    assert "cap" in update._validate_update(
        {"status": "matched", "target": {**target, "category": "cpu"}, "price": 4000.0}
    )


def test_catalog_matcher_rejects_wrong_products_and_specs():
    memory_row = {
        "category": "memory", "brand": "Corsair",
        "model": "Vengeance 32 GB", "name": "Corsair Vengeance 32 GB",
        "capacity_gb": 32, "module_type": "DDR5", "speed_ghz": 6.0,
        "cas_timing": 36, "modules": 2, "price": 450,
    }
    req = update._catalog_row_requirements(memory_row, "memory")
    good = update._catalog_product_info({
        "ItemNumber": "1",
        "WebDescription": "CORSAIR Vengeance 32GB (2 x 16GB) DDR5 6000 (PC5 48000) CL36 Desktop Memory",
        "Price": {"FinalPrice": 499.99},
    })
    assert update._catalog_matches(req, good)
    assert not update._catalog_matches(req, update._catalog_product_info({
        "ItemNumber": "1b",
        "WebDescription": "CORSAIR Vengeance RGB 32GB (2 x 16GB) DDR5 6000 CL36 Desktop Memory",
        "Price": {"FinalPrice": 499.99},
    }))
    sodimm = update._catalog_row_requirements(dict(memory_row, model="Ripjaws 32 GB"),
                                              "memory")
    assert not update._catalog_matches(sodimm, update._catalog_product_info({
        "ItemNumber": "1c",
        "WebDescription": "G.SKILL Ripjaws 32GB (2 x 16GB) DDR5 6000 CL36 SO-DIMM Laptop Memory",
        "Price": {"FinalPrice": 199},
    }))
    wrong_speed = update._catalog_product_info({
        "ItemNumber": "2",
        "WebDescription": "CORSAIR Vengeance 32GB (2 x 16GB) DDR5 4800 (PC5 38400) CL36 Desktop Memory",
        "Price": {"FinalPrice": 499.99},
    })
    assert not update._catalog_matches(req, wrong_speed)
    wrong_cas = update._catalog_product_info({
        "ItemNumber": "3",
        "WebDescription": "CORSAIR Vengeance 32GB (2 x 16GB) DDR5 6000 (PC5 48000) CL40 Desktop Memory",
        "Price": {"FinalPrice": 499.99},
    })
    assert not update._catalog_matches(req, wrong_cas)
    wrong_brand = update._catalog_product_info({
        "ItemNumber": "4",
        "WebDescription": "GIGASTONE 32GB DDR5 6000 CL36 Desktop Memory",
        "Price": {"FinalPrice": 499.99},
    })
    assert not update._catalog_matches(req, wrong_brand)

    storage_row = {
        "category": "storage", "brand": "Samsung", "model": "860 Evo",
        "name": "Samsung 860 Evo", "capacity_gb": 1000,
        "interface": "SATA 6 Gb/s", "form_factor": '2.5"',
        "storage_type": "SSD", "price": 150,
    }
    sreq = update._catalog_row_requirements(storage_row, "storage")
    assert not update._catalog_matches(sreq, update._catalog_product_info({
        "ItemNumber": "5",
        "WebDescription": "SAMSUNG SSD 9100 PRO 1TB, PCIe 5.0 x4 M.2 2280, NVMe 2.0 Internal SSD",
        "Price": {"FinalPrice": 200},
    }))
    assert update._catalog_matches(sreq, update._catalog_product_info({
        "ItemNumber": "6",
        "WebDescription": "Samsung 860 EVO 1TB 2.5-inch SATA III Internal SSD",
        "Price": {"FinalPrice": 149.99},
    }))
    msata_row = dict(storage_row, model="KC600", name="Kingston KC600", brand="Kingston")
    kc_req = update._catalog_row_requirements(msata_row, "storage")
    assert not update._catalog_matches(kc_req, update._catalog_product_info({
        "ItemNumber": "7",
        "WebDescription": "Kingston KC600 256GB mSATA SATA III Internal SSD",
        "Price": {"FinalPrice": 50},
    }))

    psu_row = {
        "category": "psu", "brand": "Antec",
        "model": "EarthWatts Platinum", "name": "Antec EarthWatts Platinum",
        "wattage": 550, "efficiency": "80+ Platinum", "price": 100,
    }
    preq = update._catalog_row_requirements(psu_row, "psu")
    assert not update._catalog_matches(preq, update._catalog_product_info({
        "ItemNumber": "8",
        "WebDescription": "Thermaltake Smart Series 550W 80 Plus Platinum Power Supply",
        "Price": {"FinalPrice": 80},
    }))
    assert update._catalog_matches(preq, update._catalog_product_info({
        "ItemNumber": "9",
        "WebDescription": "Antec EarthWatts Platinum 550W 80 PLUS Platinum Power Supply",
        "Price": {"FinalPrice": 95},
    }))

    board_row = {
        "category": "motherboard", "brand": "ASRock",
        "model": "B550 Phantom Gaming 4", "name": "ASRock B550 Phantom Gaming 4",
        "socket": "AM4", "form_factor": "ATX", "price": 130,
    }
    breq = update._catalog_row_requirements(board_row, "motherboard")
    assert not update._catalog_matches(breq, update._catalog_product_info({
        "ItemNumber": "10",
        "WebDescription": "ASRock B550M Phantom Gaming 4 AM4 AMD B550 DDR4 Motherboard",
        "Price": {"FinalPrice": 79.99},
    }))
    assert update._catalog_matches(breq, update._catalog_product_info({
        "ItemNumber": "11",
        "WebDescription": "ASRock B550 Phantom Gaming 4 AM4 AMD B550 DDR4 Motherboard",
        "Price": {"FinalPrice": 129.99},
    }))
    msi_a = {
        "category": "motherboard", "brand": "Asus",
        "model": "PRIME B550M-A", "name": "Asus PRIME B550M-A",
        "socket": "AM4", "form_factor": "Micro ATX", "price": 139,
    }
    areq = update._catalog_row_requirements(msi_a, "motherboard")
    assert not update._catalog_matches(areq, update._catalog_product_info({
        "ItemNumber": "11b",
        "WebDescription": "ASUS PRIME B550M-K WIFI AM4 mATX motherboard, DDR4, PCIe 4.0, 2xM.2, USB Type-A, SATA 6 Gbps",
        "Price": {"FinalPrice": 99.99},
    }))

    case_row = {
        "category": "case", "brand": "Lian Li",
        "name": "Lian Li V100 ATX Mid-Tower PC Case, 4 x 120mm Fans",
        "form_factor": "ATX Mid Tower", "price": 80,
    }
    creq = update._catalog_row_requirements(case_row, "case")
    assert not update._catalog_matches(creq, update._catalog_product_info({
        "ItemNumber": "12",
        "WebDescription": "Lian Li VECTOR V100 MINI Compact PC Case",
        "Price": {"FinalPrice": 53.99},
    }))
    assert update._catalog_matches(creq, update._catalog_product_info({
        "ItemNumber": "13",
        "WebDescription": "Lian Li V100 ATX Mid-Tower PC Case, 4 x 120mm Fans",
        "Price": {"FinalPrice": 79.99},
    }))
    comma_row = {
        "category": "case", "brand": "MONTECH",
        "name": "MONTECH, KING 95 PRO Dual-Chamber ATX Mid-Tower PC Gaming Case",
        "form_factor": "ATX Mid Tower", "price": 120,
    }
    mreq = update._catalog_row_requirements(comma_row, "case")
    assert mreq["model_tokens"][:3] == ["king", "95", "pro"]
    assert not update._catalog_matches(mreq, update._catalog_product_info({
        "ItemNumber": "14",
        "WebDescription": "Montech X3 Mesh ATX Mid-Tower Gaming Case",
        "Price": {"FinalPrice": 69.99},
    }))
    assert update._catalog_matches(mreq, update._catalog_product_info({
        "ItemNumber": "15",
        "WebDescription": "MONTECH, KING 95 PRO Dual-Chamber ATX Mid-Tower PC Gaming Case",
        "Price": {"FinalPrice": 119.99},
    }))


def test_cpu_matcher_strips_clock_and_rejects_variants():
    row = {
        "category": "cpu", "brand": "Intel",
        "name": "Intel Core i5-10400F @ 2.90GHz",
        "price": 66.9, "mark": 12000,
    }
    req = update._cpu_requirements(row)
    assert req["model_tokens"] == ["core", "i5", "10400f"]
    good = update._catalog_product_info({
        "ItemNumber": "1",
        "WebDescription": "Intel Core i5-10400F - Core i5 10th Gen 6-Core 2.9 GHz LGA 1200 Desktop Processor",
        "Price": {"FinalPrice": 72.99},
    })
    assert update._cpu_matches(req, good)
    assert not update._cpu_matches(req, update._catalog_product_info({
        "ItemNumber": "2",
        "WebDescription": "Intel Core i5-14400F - Core i5 14th Gen 10-Core Processor",
        "Price": {"FinalPrice": 149.99},
    }))
    assert not update._cpu_matches(req, update._catalog_product_info({
        "ItemNumber": "3",
        "WebDescription": "Intel Core i5-10400F Laptop Notebook Processor",
        "Price": {"FinalPrice": 72.99},
    }))
    assert not update._cpu_matches(req, update._catalog_product_info({
        "ItemNumber": "4",
        "WebDescription": "Lenovo ThinkCentre M90s Desktop - Intel Core i5-10400F (2.9 GHz) 16GB RAM 512GB SSD Windows 11",
        "Price": {"FinalPrice": 699.99},
    }))
    assert not update._cpu_matches(req, update._catalog_product_info({
        "ItemNumber": "5",
        "WebDescription": "iBUYPOWER Gaming PC Desktop Computer Intel Core i5-10400F CPU RTX 3060",
        "Price": {"FinalPrice": 799.99},
    }))

    ryzen = update._cpu_requirements({
        "brand": "AMD", "name": "AMD Ryzen 5 9600",
    })
    assert update._cpu_matches(ryzen, update._catalog_product_info({
        "ItemNumber": "6",
        "WebDescription": "AMD Ryzen 5 9000 9600 Hexa-core (6 Core) 3.80 GHz Processor",
        "Price": {"FinalPrice": 249.99},
    }))
    assert not update._cpu_matches(ryzen, update._catalog_product_info({
        "ItemNumber": "7",
        "WebDescription": "AMD Ryzen 5 9600X - Ryzen 5 9000 Series Granite Ridge 6-Core 3.9 GHz Processor",
        "Price": {"FinalPrice": 209.0},
    }))


def test_refresh_cpu_pool_updates_overrides_and_target_scope():
    current_cache = {
        "cpus": [
            {"name": "Intel Core i5-10400F @ 2.90GHz", "brand": "Intel",
             "price": 66.9, "mark": 12000, "price_source": "Newegg",
             "price_updated": "2026-11-28T22:45:20+00:00"},
            {"name": "AMD Ryzen 7 9800X3D", "brand": "AMD",
             "price": 400.0, "mark": 36000, "source": "PassMark CPU Benchmarks"},
            {"name": "Intel Xeon Gold 6132 @ 2.60GHz", "brand": "Intel",
             "price": 65.0, "mark": 18000, "source": "PassMark CPU Benchmarks"},
        ]
    }
    now = datetime.now(timezone.utc)
    stale = (now - timedelta(days=5)).isoformat()
    fresh = (now - timedelta(hours=1)).isoformat()
    modern = {
        "cpu_prices": [
            {
                "key": "i5-10400f", "name": "Old", "price": 66.9,
                "source": "Newegg", "updated": stale,
            },
            {
                "key": "oldcpu", "name": "Old CPU", "price": 99.0,
                "source": "PCPartPicker", "updated": stale,
            },
            {
                "key": "soldoutcpu", "name": "Recently checked CPU", "price": 199.0,
                "source": "Newegg", "updated": fresh,
            },
        ],
        "pcpp_cpu_prices": [{
            "key": "ryzen79800x3d", "name": "Old", "price": 369.99,
            "source": "PCPartPicker", "updated": stale,
        }],
    }
    products = [
        {
            "ItemNumber": "1",
            "WebDescription": "Intel Core i5-10400F - Core i5 10th Gen 6-Core Desktop Processor",
            "Price": {"FinalPrice": 72.99},
        },
        {
            "ItemNumber": "2",
            "WebDescription": "AMD Ryzen 7 9800X3D - Ryzen 7 9000 Series 8-Core Desktop Processor",
            "Price": {"FinalPrice": 444.0},
        },
        {
            "ItemNumber": "3",
            "WebDescription": "Intel Xeon Gold 6132 14-Core Server Processor",
            "Price": {"FinalPrice": 65.0},
        },
    ]

    def page_search(query, page):
        return products

    summary, updated = update.refresh_cpu_pool(
        current_cache, modern, workers=1, pages=1,
        page_search=page_search, dry_run=True,
    )
    assert summary["matched"] == 2
    assert summary["targets"] == 2  # ineligible PassMark-only Xeon is not targeted
    assert summary["pruned"] == 1
    keys = {item["key"] for item in summary["updates"]}
    assert keys == {"i5-10400f", "ryzen79800x3d"}
    prices = {row["key"]: row["price"] for row in updated["cpu_prices"]}
    assert prices["i5-10400f"] == 72.99
    assert prices["ryzen79800x3d"] == 444.0
    # Stale unmatched override is removed (PassMark fallback will be used),
    # while a recently refreshed override is kept for a later retry.
    assert "oldcpu" not in prices
    assert prices["soldoutcpu"] == 199.0
    assert updated["pcpp_cpu_prices"] == []
    assert modern["cpu_prices"][0]["price"] == 66.9


def test_refresh_cpu_pool_keeps_overrides_when_pool_is_empty():
    current_cache = {
        "cpus": [{
            "name": "Intel Core i5-10400F @ 2.90GHz", "brand": "Intel",
            "price": 66.9, "mark": 12000, "price_source": "Newegg",
            "price_updated": "2026-11-28T22:45:20+00:00",
        }]
    }
    modern = {
        "cpu_prices": [{
            "key": "i5-10400f", "name": "Old", "price": 66.9,
            "source": "Newegg", "updated": "2026-11-28T22:45:20+00:00",
        }],
        "pcpp_cpu_prices": [],
    }
    summary, updated = update.refresh_cpu_pool(
        current_cache, modern, workers=1, pages=1,
        page_search=lambda query, page: [], dry_run=True,
    )
    assert summary["matched"] == 0 and summary["pruned"] == 0
    assert updated["cpu_prices"][0]["price"] == 66.9


def test_refresh_catalog_categories_updates_rows_and_derived_fields():
    modern = {"memory": [{
        "category": "memory", "brand": "Corsair",
        "model": "Vengeance 32 GB", "name": "Corsair Vengeance 32 GB",
        "capacity_gb": 32, "module_type": "DDR5", "speed_ghz": 6.0,
        "cas_timing": 36, "modules": 2, "module_size_gb": 16.0,
        "price": 400.0, "price_per_gb": 12.5, "value": 0.08,
        "source": "PCPartPicker (manual export)", "source_url": "https://pcpartpicker.com",
    }]}

    def page_search(query, page):
        return [{
            "ItemNumber": "1",
            "WebDescription": "CORSAIR Vengeance 32GB (2 x 16GB) DDR5 6000 (PC5 48000) CL36 Desktop Memory",
            "Price": {"FinalPrice": 450.0},
        }]

    summary, updated = update.refresh_catalog_categories(
        modern, categories=["memory"], workers=1, pages=1,
        page_search=page_search, dry_run=True,
    )
    stats = summary["categories"]["memory"]
    assert stats["pool"] == 1 and stats["matched"] == 1 and stats["changed"] == 1
    row = updated["memory"][0]
    assert row["price"] == 450.0
    assert row["price_per_gb"] == round(450 / 32, 4)
    assert row["value"] == round(32 / 450, 4)
    assert row["price_source"] == "Newegg"
    assert row["price_link"] == row["link"]
    assert row["price_updated"] == summary["generated_at"]
    assert modern["memory"][0]["price"] == 400.0

    # A wild price jump is rejected and the row keeps its old price.
    def expensive_search(query, page):
        return [{
            "ItemNumber": "1",
            "WebDescription": "CORSAIR Vengeance 32GB (2 x 16GB) DDR5 6000 CL36 Desktop Memory",
            "Price": {"FinalPrice": 5000.0},
        }]

    summary2, updated2 = update.refresh_catalog_categories(
        modern, categories=["memory"], workers=1, pages=1,
        page_search=expensive_search, dry_run=True,
    )
    assert summary2["categories"]["memory"]["skipped_price"] == 1
    assert updated2["memory"][0]["price"] == 400.0


def test_refresh_dry_run_uses_injected_search(tmp_path):
    cache = {
        "cpus": [{"name": "AMD Ryzen 7 9800X3D", "price": 369.99, "mark": 36000}],
        "gpus": [],
    }
    modern = {"cpu_prices": [{"key": "ryzen79800x3d", "price": 369.99}],
              "pcpp_cpu_prices": []}

    def search(query):
        return [{
            "ItemNumber": "19-113-877",
            "WebDescription": "AMD Ryzen 7 9800X3D - Ryzen 7 9000 Series",
            "Price": {"FinalPrice": 444.0},
        }]

    summary, new_parts = update.refresh(
        cache, modern, workers=1, search=search, dry_run=True
    )
    assert summary["targets"] == 1
    assert summary["matched"] == 1
    assert summary["updates"][0]["price"] == 444.0
    assert new_parts["cpu_prices"][0]["price"] == 444.0
    assert modern["cpu_prices"][0]["price"] == 369.99
