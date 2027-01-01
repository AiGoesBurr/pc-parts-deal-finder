import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import autobuild


def _row(name, price, **extra):
    row = {"name": name, "price": price}
    row.update(extra)
    return row


def test_fingerprint_changes_for_eligibility_fields():
    base = {
        "storage": [{
            "name": "SSD", "price": 100, "capacity_gb": 1000,
            "storage_type": "SSD", "interface": "SATA 6 Gb/s",
            "form_factor": '2.5"',
        }],
        "memory": [{
            "name": "RAM", "price": 100, "capacity_gb": 16,
            "module_type": "DDR5", "error_correction": None,
        }],
        "psu": [{
            "name": "PSU", "price": 100, "wattage": 650,
            "efficiency": "80+ Gold", "atx_version": "3.0",
        }],
    }
    before = autobuild._cache_fingerprint(base)
    changed_storage = {
        **base,
        "storage": [dict(base["storage"][0], interface="M.2 (M)")],
    }
    changed_memory = {
        **base,
        "memory": [dict(base["memory"][0], error_correction="ECC")],
    }
    changed_psu = {
        **base,
        "psu": [dict(base["psu"][0], atx_version="3.1")],
    }
    assert autobuild._cache_fingerprint(changed_storage) != before
    assert autobuild._cache_fingerprint(changed_memory) != before
    assert autobuild._cache_fingerprint(changed_psu) != before


def test_build_returns_closest_when_budget_is_too_low():
    cache = {
        "cpus": [{"name": "AMD Ryzen 5 7600", "price": 100, "mark": 20000,
                  "tdp": 65}],
        "gpus": [{"name": "Intel Arc A310", "price": 100, "score": 5000,
                  "vram_gb": 4}],
        "motherboard": [{"name": "Test B650", "socket": "AM5",
                         "form_factor": "ATX", "max_ram_gb": 128,
                         "price": 60}],
        "memory": [{"name": "Corsair Vengeance 32 GB", "module_type": "DDR5",
                    "capacity_gb": 32, "price": 50, "price_per_gb": 1.56}],
        "storage": [{"name": "Samsung 990 Pro", "storage_type": "SSD",
                     "interface": "M.2 (M)", "form_factor": "M.2-2280",
                     "capacity_gb": 1000, "price": 40, "price_per_gb": 0.04}],
        "psu": [{"name": "Test 650W", "wattage": 650, "price": 40,
                 "efficiency": "80+ Gold", "atx_version": "3.1"}],
        "case": [{"name": "Test ATX Case", "form_factor": "ATX Mid Tower",
                  "price": 30}],
        "cooler": [{"name": "Test Cooler", "price": 20}],
        "_saved_at": 123,
        "_region": "us",
    }
    low = autobuild.build_within_budget(cache, 300)
    assert low["ok"] is True
    assert low["over_budget"] is True
    assert low["total"] > 300
    assert low["power_watts"] >= 65
    assert low["fps_1440p"] is not None
    assert "cpu" in low["explanations"] and "gpu" in low["explanations"]

    fit = autobuild.build_within_budget(cache, 500)
    assert fit["ok"] is True
    assert fit["over_budget"] is False
    assert fit["total"] <= 500


def test_concurrent_autobuild_budgets_do_not_race(monkeypatch):
    import threading
    import time

    cache = {"_saved_at": 1, "_region": "us"}
    results = []
    errors = []

    def fake_build(cache_data, budget):
        time.sleep(0.01)
        return {"ok": True, "budget": budget}

    def worker(budget):
        try:
            results.append(autobuild.build_within_budget(cache, budget))
        except Exception as exc:
            errors.append(exc)

    monkeypatch.setattr(autobuild, "_build", fake_build)
    monkeypatch.setattr(autobuild, "_results", {})
    threads = [
        threading.Thread(target=worker, args=(budget,))
        for budget in (500, 600, 700, 800)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert not [t for t in threads if t.is_alive()]
    assert not errors
    assert sorted(item["budget"] for item in results) == [500, 600, 700, 800]


def test_attempt_picks_a_cheaper_gpu_that_fits_the_total_budget():
    cpu = _row("AMD Ryzen 5 7600", 290, mark=20000, tdp=65, socket="AM5")
    board = _row("Test B650", 120, socket="AM5", form_factor="ATX", max_ram_gb=128)
    ram = _row("Corsair 32 GB DDR5", 80, module_type="DDR5", capacity_gb=32,
               price_per_gb=2.5)
    case = _row("Test ATX Case", 80, form_factor="ATX Mid Tower")
    storage = _row("Test NVMe 1 TB", 80, price_per_gb=0.08, capacity_gb=1000)
    cooler = _row("Test Cooler", 50)
    expensive_gpu = _row("RTX 4070", 400, score=20000, vram_gb=12)
    cheaper_gpu = _row("RTX 4060", 200, score=15000, vram_gb=8)
    psu = _row("Test 850 W", 100, wattage=850, efficiency="80+ Gold")
    ctx = {
        "boards": {"AM5": [board]},
        "rams": {"DDR5": [ram]},
        "gpus": [expensive_gpu, cheaper_gpu],
        "storages": [storage],
        "psus": [psu],
        "cases": [case],
        "coolers": [cooler],
    }
    picks = autobuild._attempt(cpu, "AM5", 1000, 1.25, ctx)
    assert picks is not None
    assert picks["gpu"]["name"] == "RTX 4060"
    assert sum(row["price"] for row in picks.values()) <= 1000
