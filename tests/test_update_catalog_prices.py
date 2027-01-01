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

    # Model prefixes that are really longer variants must not match.
    ex5 = update._catalog_row_requirements({
        "category": "case", "brand": "Phanteks",
        "name": "Phanteks EX5, ATX Multi-Chamber PC Case, S25-120 Fan, ARGB LED, Black",
        "form_factor": "ATX Mid Tower", "price": 110,
    }, "case")
    assert not update._catalog_matches(ex5, update._catalog_product_info({
        "ItemNumber": "16",
        "WebDescription": "Phanteks EX5 PLUS, ATX Multi-Chamber PC Case, 360 AIO Included, ARGB LED, Black",
        "Price": {"FinalPrice": 159.99},
    }))
    define7 = update._catalog_row_requirements({
        "category": "case", "brand": "Fractal Design",
        "name": "Fractal Design Define 7", "form_factor": "ATX Mid Tower", "price": 190,
    }, "case")
    assert not update._catalog_matches(define7, update._catalog_product_info({
        "ItemNumber": "17",
        "WebDescription": "Fractal Design Define 7 Compact Black Brushed Aluminum/Steel ATX Compact Silent Mid Tower Computer Case",
        "Price": {"FinalPrice": 124.99},
    }))
    psu_non_ii = update._catalog_row_requirements({
        "category": "psu", "brand": "MSI",
        "name": "MSI MPG A1000GS PCIE5, Fully Modular Gaming 1000W Power Supply",
        "wattage": 1000, "efficiency": "80+ Gold", "price": 100,
    }, "psu")
    assert not update._catalog_matches(psu_non_ii, update._catalog_product_info({
        "ItemNumber": "18",
        "WebDescription": "MSI MPG A1000GS PCIE5 II, Fully Modular Gaming 1000W Power Supply, 80+ Gold",
        "Price": {"FinalPrice": 109.99},
    }))
    # Malformed legacy PSU rows (brand is only a wattage) must not match.
    malformed = update._catalog_row_requirements({
        "category": "psu", "brand": "850W,", "model": None,
        "name": "850W, ATX, single +12V rails ...",
        "wattage": 850, "efficiency": "80+ Gold", "price": 112,
    }, "psu")
    assert malformed is None


def test_memory_matcher_requires_cl_modules_and_uses_row_name_fallbacks():
    row = {
        "category": "memory", "brand": "G.SKILL",
        "name": "G.SKILL Ripjaws V Series (XMP) DDR4 RAM 16GB (2x8GB) 3600MT/s CL16-19-19-39 (F4-3600C16D-16GVKC)",
        "model": None, "speed_ghz": None, "cas_timing": None, "modules": None,
        "module_size_gb": None, "capacity_gb": 16, "module_type": "DDR4", "price": 212.99,
    }
    req = update._catalog_row_requirements(row, "memory")
    assert req["speed_mhz"] == 3600
    assert req["cas"] == 16
    assert req["modules"] == 2 and req["module_size_gb"] == 8
    wrong_speed = update._catalog_product_info({
        "ItemNumber": "1",
        "WebDescription": "G.SKILL Ripjaws V Series 16GB (2 x 8GB) DDR4 3200 CL16 Desktop Memory",
        "Price": {"FinalPrice": 129.99},
    })
    assert not update._catalog_matches(req, wrong_speed)
    good = update._catalog_product_info({
        "ItemNumber": "2",
        "WebDescription": "G.SKILL Ripjaws V Series 16GB (2 x 8GB) DDR4 3600 CL16 Desktop Memory",
        "Price": {"FinalPrice": 212.99},
    })
    assert update._catalog_matches(req, good)
    # CL30/CL36 kits must reject a listing that omits CL.
    kit = update._catalog_row_requirements({
        "category": "memory", "brand": "CORSAIR",
        "name": "CORSAIR Vengeance RGB 32GB (2 x 16GB) DDR5 6000 CL30 Desktop Memory",
        "capacity_gb": 32, "module_type": "DDR5", "speed_ghz": 6.0,
        "cas_timing": 30, "modules": 2, "module_size_gb": 16, "price": 579.99,
    }, "memory")
    no_cl = update._catalog_product_info({
        "ItemNumber": "3",
        "WebDescription": "CORSAIR Vengeance RGB 32GB 288-Pin PC RAM DDR5 6000 Desktop Memory Model CMH32GX5M1D6000Z40",
        "Price": {"FinalPrice": 539.99},
    })
    assert not update._catalog_matches(kit, no_cl)
    single_module = update._catalog_product_info({
        "ItemNumber": "4",
        "WebDescription": "CORSAIR Vengeance RGB 32GB DDR5 6000 CL30 Desktop Memory",
        "Price": {"FinalPrice": 539.99},
    })
    assert not update._catalog_matches(kit, single_module)
    correct = update._catalog_product_info({
        "ItemNumber": "5",
        "WebDescription": "CORSAIR Vengeance RGB 32GB (2 x 16GB) DDR5 6000 CL30 Desktop Memory",
        "Price": {"FinalPrice": 579.99},
    })
    assert update._catalog_matches(kit, correct)

    # Live quote matcher also requires module count and CL evidence.
    assert not newegg_quote._matches(
        "memory",
        "CORSAIR Vengeance RGB 32GB DDR5 6000 CL30 2 x 16GB",
        {
            "WebDescription": "CORSAIR Vengeance RGB 32GB DDR5 6000 Desktop Memory",
            "Price": {"FinalPrice": 539.99},
        },
    )
    assert not newegg_quote._matches(
        "memory",
        "CORSAIR Vengeance RGB 32GB DDR5 6000 CL30 2 x 16GB",
        {
            "WebDescription": "CORSAIR Vengeance RGB 32GB DDR5 6000 CL36 (2 x 16GB) Desktop Memory",
            "Price": {"FinalPrice": 539.99},
        },
    )


def test_capacity_parser_ignores_bandwidth_units():
    assert newegg_quote._capacity_gb("ASUS TUF GeForce RTX 5090 32GB GDDR7 512-bit 1792GB/s") == 32.0
    assert newegg_quote._capacity_gb("Intel Arc B580 12GB 192 Bit GDDR6 456Gb/s") == 12.0
    assert newegg_quote._capacity_gb("GPU 16GB 1.8TB/s bandwidth") == 16.0
    product = {
        "WebDescription": "Intel Arc B580 12GB 192 Bit GDDR6 456Gb/s Graphics Card",
        "Price": {"FinalPrice": 249.99},
    }
    assert newegg_quote._matches("gpu", "Intel Arc B580 12GB", product)


def test_live_quote_rejects_longer_variant_prefix():
    product = {
        "WebDescription": "ASUS PRIME B550M-K WIFI AM4 mATX motherboard, DDR4, PCIe 4.0",
        "Price": {"FinalPrice": 99.99},
    }
    assert not newegg_quote._matches("motherboard", "Asus PRIME B550M-K", product)
    assert newegg_quote._matches("motherboard", "ASUS PRIME B550M-K WIFI", product)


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
            {"name": "AMD Ryzen 5 7600", "brand": "AMD",
             "price": 199.0, "mark": 25000, "source": "PassMark CPU Benchmarks"},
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
                "key": "ryzen57600", "name": "Old CPU", "price": 99.0,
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
    assert summary["targets"] == 3  # ineligible PassMark-only Xeon is not targeted
    assert summary["pruned"] == 1
    keys = {item["key"] for item in summary["updates"]}
    assert keys == {"i5-10400f", "ryzen79800x3d"}
    prices = {row["key"]: row["price"] for row in updated["cpu_prices"]}
    assert prices["i5-10400f"] == 72.99
    assert prices["ryzen79800x3d"] == 444.0
    # Stale unmatched override is removed (PassMark fallback will be used),
    # while a recently refreshed override is kept for a later retry.
    assert "ryzen57600" not in prices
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


def test_refresh_cpu_pool_does_not_prune_on_partial_pool_errors():
    stale = "2026-11-28T22:45:20+00:00"
    current_cache = {
        "cpus": [
            {"name": "Intel Core i5-14400", "brand": "Intel",
             "price": 169.98, "mark": 23000},
            {"name": "AMD Ryzen 7 9800X3D", "brand": "AMD",
             "price": 444.0, "mark": 36000},
        ]
    }
    modern = {
        "cpu_prices": [
            {"key": "i5-14400", "name": "Old", "price": 169.98,
             "source": "Newegg", "updated": stale},
            {"key": "ryzen79800x3d", "name": "Old", "price": 444.0,
             "source": "Newegg", "updated": stale},
        ],
        "pcpp_cpu_prices": [],
    }

    def page_search(query, page):
        if query == "CPU processor" and page == 1:
            return [{
                "ItemNumber": "1",
                "WebDescription": "AMD Ryzen 7 9800X3D - Ryzen 7 9000 Series Desktop Processor",
                "Price": {"FinalPrice": 444.0},
            }]
        raise RuntimeError("upstream timeout")

    summary, updated = update.refresh_cpu_pool(
        current_cache, modern, workers=1, pages=1,
        page_search=page_search, dry_run=True,
    )
    assert summary["errors"]
    assert summary["pruned"] == 0
    prices = {row["key"]: row["price"] for row in updated["cpu_prices"]}
    assert prices["i5-14400"] == 169.98


def test_refresh_cpu_pool_keeps_sanity_skipped_override():
    stale = "2026-11-28T22:45:20+00:00"
    current_cache = {
        "cpus": [{
            "name": "Intel Core i5-14400", "brand": "Intel",
            "price": 169.98, "mark": 23000,
        }]
    }
    modern = {
        "cpu_prices": [{
            "key": "i5-14400", "name": "Old", "price": 169.98,
            "source": "Newegg", "updated": stale,
        }],
        "pcpp_cpu_prices": [],
    }

    def page_search(query, page):
        return [{
            "ItemNumber": "1",
            "WebDescription": "Intel Core i5-14400 - Core i5 14th Gen Desktop Processor",
            "Price": {"FinalPrice": 5000.0},
        }]

    summary, updated = update.refresh_cpu_pool(
        current_cache, modern, workers=1, pages=1,
        page_search=page_search, dry_run=True,
    )
    assert summary["skipped_price"] == 1
    assert summary["pruned"] == 0
    assert updated["cpu_prices"][0]["key"] == "i5-14400"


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
