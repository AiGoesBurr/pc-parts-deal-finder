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
