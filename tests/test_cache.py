import gzip
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import cache


def test_region_lock_is_per_region():
    assert cache._region_lock("us") is cache._region_lock("us")
    assert cache._region_lock("us") is not cache._region_lock("uk")


def test_clean_cache_drops_malformed_rows():
    data = {
        "cpus": [{"name": "ok"}, "bad", None],
        "gpus": [{"name": "gpu"}],
        "memory": "not-a-list",
        "_saved_at": 123,
    }
    cleaned = cache._clean_cache(data)
    assert cleaned["cpus"] == [{"name": "ok"}]
    assert cleaned["gpus"] == [{"name": "gpu"}]
    assert cleaned["memory"] == []
    assert cleaned["_saved_at"] == 123


def test_load_cache_drops_malformed_rows(tmp_path, monkeypatch):
    path = tmp_path / "cache_us.json"
    path.write_text(json.dumps({
        "cpus": [{"name": "ok"}, "bad"],
        "gpus": [],
        "_saved_at": 123,
    }), encoding="utf-8")
    monkeypatch.setattr(cache, "_cache_path", lambda region="us": str(path))
    monkeypatch.setattr(cache, "_mem_cache", {})
    data = cache.load_cache("us")
    assert data["cpus"] == [{"name": "ok"}]
    assert data["_saved_at"] == 123


def test_clean_cache_dedupes_exact_rows():
    row = {"name": "X", "capacity_gb": 16, "price": 50, "source": "S"}
    data = {"memory": [row, dict(row), {**row, "price": 60}]}
    cleaned = cache._clean_cache(data)
    assert len(cleaned["memory"]) == 2
    variants = {
        "case": [
            {"name": "Case", "color": "Black", "price": 50},
            {"name": "Case", "color": "White", "price": 50},
        ]
    }
    assert len(cache._clean_cache(variants)["case"]) == 2


def test_save_load_cache_roundtrip(tmp_path, monkeypatch):
    path = tmp_path / "cache_us.json"
    monkeypatch.setattr(cache, "_cache_path", lambda region="us": str(path))
    monkeypatch.setattr(cache, "_mem_cache", {})
    cache.save_cache({"cpus": [{"name": "ok", "price": 1}]}, "us")
    loaded = cache.load_cache("us")
    assert loaded["cpus"][0]["name"] == "ok"
    assert loaded["_region"] == "us"


def test_load_cache_reads_gzip_fallback(tmp_path, monkeypatch):
    base = tmp_path / "cache_us.json"
    with gzip.open(str(base) + ".gz", "wt", encoding="utf-8") as handle:
        json.dump({"cpus": [{"name": "gz"}], "_saved_at": 1}, handle)
    monkeypatch.setattr(cache, "_cache_path", lambda region="us": str(base))
    monkeypatch.setattr(cache, "_mem_cache", {})
    data = cache.load_cache("us")
    assert data["cpus"][0]["name"] == "gz"


def test_is_stale_and_price_map(monkeypatch):
    monkeypatch.setattr(cache, "CACHE_TTL", 600)
    assert cache.is_stale(None)
    assert not cache.is_stale({"_saved_at": time.time()})
    assert cache.is_stale({"_saved_at": time.time() - 99999})
    prices = cache._price_map({
        "cpus": [{"name": "CPU", "price": 100}, {"name": "No price"}],
        "gpus": "not a list",
    })
    assert prices["cpus"]["CPU"] == 100


def test_history_roundtrip(tmp_path, monkeypatch):
    path = tmp_path / "history_us.json"
    monkeypatch.setattr(cache, "_history_path", lambda region="us": str(path))
    history = [{"date": "2026-12-01", "ts": 1, "prices": {"cpus": {"CPU": 100}}}]
    cache._save_history(history, "us")
    assert cache._load_history("us") == history
    assert cache.get_price_history("cpu", "CPU", "us") == [{"ts": 1, "price": 100}]


def test_merge_modern_parts_replaces_and_appends():
    payload = {"memory": [{"name": "A", "capacity_gb": 16, "price": 1}]}
    cache._merge_modern_parts(payload, {"memory": [
        {"name": "A", "capacity_gb": 16, "price": 2},
        {"name": "B", "capacity_gb": 32, "price": 3},
    ]})
    assert [row["price"] for row in payload["memory"]] == [2, 3]
    assert all(row["_usd"] for row in payload["memory"])


def test_convert_row_price_refreshes_derived_values():
    memory = {"price": 100, "capacity_gb": 16, "price_per_gb": 6.25, "value": 0.16}
    cache._convert_row_price("memory", memory, 1.25)
    assert memory["price"] == 125
    assert memory["price_per_gb"] == 7.8125
    assert memory["value"] == 0.128
    assert "_usd" not in memory

    psu = {"price": 100, "wattage": 500, "value": 5}
    cache._convert_row_price("psu", psu, 2)
    assert psu["price"] == 200
    assert psu["price_per_watt"] == 0.4
    assert psu["value"] == 2.5


def test_scratch_resistant_case_is_not_treated_as_used():
    import ranking
    scratch = {
        "name": "Fractal Design North ATX Case Scratch-Resistant Glass",
        "price": 100, "form_factor": "ATX",
    }
    assert ranking.is_eligible("case", scratch) is True
    scratched = {
        "name": "Fractal Design North ATX Case Scratched Glass",
        "price": 100, "form_factor": "ATX",
    }
    assert ranking.is_eligible("case", scratched) is False
    scratch_dent = {
        "name": "Fractal Design North ATX Case Scratch and Dent",
        "price": 100, "form_factor": "ATX",
    }
    assert ranking.is_eligible("case", scratch_dent) is False


def test_failed_cpu_scrape_does_not_double_convert_retained_prices(monkeypatch):
    import scrapers.passmark as passmark
    import scrapers.pcpp as pcpp
    import scrapers.prebuilt as prebuilt

    old = {
        "cpus": [{"name": "Test CPU 9999X", "price": 400, "mark": 1000}],
        "_saved_at": 123,
    }
    monkeypatch.setattr(cache, "load_cache", lambda region="us": old)
    monkeypatch.setattr(cache, "_fx_rate", lambda region: 1.25)
    monkeypatch.setattr(cache, "_load_history", lambda region="us": [])
    monkeypatch.setattr(cache, "_save_history", lambda history, region="us": None)
    monkeypatch.setattr(passmark, "scrape_cpus", lambda: (_ for _ in ()).throw(RuntimeError("blocked")))
    monkeypatch.setattr(passmark, "scrape_gpus", lambda: [])
    monkeypatch.setattr(pcpp, "scrape_parts", lambda region="us": {})
    monkeypatch.setattr(pcpp, "scrape_cpu_cores", lambda region="us": [])
    monkeypatch.setattr(pcpp, "scrape_gpu_specs", lambda region="us": [])
    monkeypatch.setattr(prebuilt, "scrape_prebuilts", lambda: [])

    saved = {}
    monkeypatch.setattr(cache, "save_cache", lambda payload, region="us": saved.update(payload))
    cache._do_scrape("uk")

    assert saved["cpus"][0]["price"] == 400
    assert saved["_currency"] == "GBP"
    assert "cpus" in saved["_kept_previous"]


def test_fx_failure_keeps_previous_prices(monkeypatch):
    import scrapers.passmark as passmark
    import scrapers.pcpp as pcpp
    import scrapers.prebuilt as prebuilt

    old = {
        "cpus": [{"name": "Test CPU 9999X", "price": 400, "mark": 1000}],
        "_saved_at": 123,
    }
    monkeypatch.setattr(cache, "load_cache", lambda region="us": old)
    monkeypatch.setattr(cache, "_fx_rate", lambda region: None)
    monkeypatch.setattr(cache, "_load_history", lambda region="us": [])
    monkeypatch.setattr(cache, "_save_history", lambda history, region="us": None)
    monkeypatch.setattr(passmark, "scrape_cpus", lambda: [
        {"name": "Test CPU 9999X", "price": 100, "mark": 1000},
    ])
    monkeypatch.setattr(passmark, "scrape_gpus", lambda: [])
    monkeypatch.setattr(pcpp, "scrape_parts", lambda region="us": {})
    monkeypatch.setattr(pcpp, "scrape_cpu_cores", lambda region="us": [])
    monkeypatch.setattr(pcpp, "scrape_gpu_specs", lambda region="us": [])
    monkeypatch.setattr(prebuilt, "scrape_prebuilts", lambda: [])

    saved = {}
    monkeypatch.setattr(cache, "save_cache", lambda payload, region="us": saved.update(payload))
    cache._do_scrape("uk")

    assert saved["_fx_ok"] is False
    assert saved["cpus"][0]["price"] == 400
    assert "cpus" in saved["_kept_previous"]


def test_cache_metadata_and_bounded_region_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "_mem_cache", {})
    monkeypatch.setattr(cache, "_meta_cache", {})
    paths = {}
    for region in ("us", "uk", "ca"):
        path = tmp_path / f"cache_{region}.json"
        path.write_text(json.dumps({
            "cpus": [{"name": f"{region} cpu", "price": 1}],
            "_saved_at": 100,
            "_saved_at_iso": "2026-12-22T00:00:00",
            "_region": region,
        }), encoding="utf-8")
        paths[region] = str(path)
    monkeypatch.setattr(cache, "_cache_path", lambda region="us": paths[region])

    meta = cache.cache_metadata("us")
    assert meta["available"] is True
    assert meta["saved_at"] == 100
    assert meta["counts"]["cpus"] == 1
    assert cache._mem_cache == {}

    for region in ("us", "uk", "ca"):
        cache.load_cache(region)
    assert len(cache._mem_cache) == 3
    assert len(cache._mem_cache) <= cache.MEM_CACHE_MAX_REGIONS
    assert "ca" in cache._mem_cache


def test_concurrent_region_loads_do_not_race_during_eviction(tmp_path, monkeypatch):
    import threading
    monkeypatch.setattr(cache, "_mem_cache", {})
    monkeypatch.setattr(cache, "_meta_cache", {})
    regions = ("us", "uk", "ca", "au", "de", "fr")
    paths = {}
    for region in regions:
        path = tmp_path / f"cache_{region}.json"
        path.write_text(json.dumps({
            "cpus": [{"name": f"{region} cpu", "price": 1}],
            "_saved_at": 100,
            "_saved_at_iso": "2026-12-22T00:00:00",
            "_region": region,
        }), encoding="utf-8")
        paths[region] = str(path)
    monkeypatch.setattr(cache, "_cache_path", lambda region="us": paths[region])
    barrier = threading.Barrier(len(regions))
    errors = []

    def worker(region):
        try:
            barrier.wait(timeout=5)
            for _ in range(80):
                assert cache.load_cache(region)["cpus"][0]["name"].startswith(region)
        except Exception as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(region,))
        for region in regions
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert len(cache._mem_cache) <= cache.MEM_CACHE_MAX_REGIONS


def test_cpu_price_override_updates_value():
    name = "AMD Ryzen 7 9800X3D"
    payload = {"cpus": [{"name": name, "price": 500, "mark": 1000}], "gpus": []}
    cache._apply_price_overrides(payload, {"cpu_prices": [{
        "key": cache.cpu_model_key(name),
        "price": 300,
        "source": "Newegg",
        "link": "https://example.com/cpu",
        "updated": "2026-12-01",
    }]})
    assert payload["cpus"][0]["price"] == 300
    assert payload["cpus"][0]["value"] == round(1000 / 300, 2)


def test_passmark_price_timestamp_survives_override_cleanup():
    payload = {
        "cpus": [
            {
                "name": "Intel Core i9-13900K",
                "price": 449.0,
                "mark": 50000,
                "source": "PassMark CPU Benchmarks",
                "price_updated": "2027-01-01T10:00:00+00:00",
            },
            {
                "name": "AMD Ryzen 7 9800X3D",
                "price": 418.0,
                "mark": 36000,
                "source": "PassMark CPU Benchmarks",
                "price_updated": "2027-01-01T10:00:00+00:00",
            },
        ],
        "gpus": [],
    }
    cache._apply_price_overrides(payload, {"cpu_prices": [{
        "key": "ryzen79800x3d",
        "price": 444.0,
        "source": "Newegg",
        "link": "https://example.com/cpu",
        "updated": "2027-01-01T12:00:00+00:00",
    }]})
    fallback, overridden = payload["cpus"]
    assert fallback["price"] == 449.0
    assert fallback["price_updated"] == "2027-01-01T10:00:00+00:00"
    assert "price_source" not in fallback
    assert overridden["price"] == 444.0
    assert overridden["price_source"] == "Newegg"
    assert overridden["price_updated"] == "2027-01-01T12:00:00+00:00"


def test_price_history_same_day_snapshot_is_replaced(tmp_path, monkeypatch):
    path = tmp_path / "price_history_us.json"
    monkeypatch.setattr(cache, "_history_path", lambda region="us": str(path))
    cache._save_history([
        {"date": "2027-01-01", "ts": 1, "prices": {"cpus": {"CPU": 100}}},
    ], "us")
    changed = cache._record_price_history(
        "us", {"cpus": [{"name": "CPU", "price": 80}]}, retained_keys=()
    )
    assert changed is True
    history = cache._load_history("us")
    assert len(history) == 1
    assert history[0]["prices"]["cpus"]["CPU"] == 80
    assert history[0]["ts"] > 1


def test_partial_refresh_merges_price_history(tmp_path, monkeypatch):
    path = tmp_path / "price_history_us.json"
    monkeypatch.setattr(cache, "_history_path", lambda region="us": str(path))
    cache._save_history([
        {"date": "2026-12-31", "ts": 1, "prices": {"cpus": {"CPU": 111}}},
    ], "us")
    # A partial refresh merges only fresh categories and later complete refresh
    # replaces today's snapshot with the canonical full set.
    changed = cache._record_price_history(
        "us", {"cpus": [{"name": "CPU", "price": 100}]},
        retained_keys=(), today="2027-01-01", replace=False,
    )
    assert changed is True
    history = cache._load_history("us")
    assert history[-1]["prices"]["cpus"]["CPU"] == 100
    changed = cache._record_price_history(
        "us", {"cpus": [{"name": "CPU", "price": 90}],
               "gpus": [{"name": "GPU", "price": 500}]},
        retained_keys=(), today="2027-01-01", replace=True,
    )
    assert changed is True
    history = cache._load_history("us")
    assert len(history) == 2
    assert history[-1]["prices"]["cpus"]["CPU"] == 90
    assert history[-1]["prices"]["gpus"]["GPU"] == 500


def test_stale_override_does_not_shadow_fresh_scrape_price():
    payload = {
        "cpus": [{
            "name": "AMD Ryzen 7 9800X3D",
            "price": 418.0,
            "mark": 36000,
            "source": "PassMark CPU Benchmarks",
            "price_updated": "2027-01-01T10:00:00+00:00",
        }],
        "gpus": [],
    }
    cache._apply_price_overrides(payload, {"cpu_prices": [{
        "key": "ryzen79800x3d",
        "price": 300.0,
        "source": "Newegg",
        "link": "https://example.com/old",
        "updated": "2026-11-28T22:45:20+00:00",
    }]})
    row = payload["cpus"][0]
    assert row["price"] == 418.0
    assert "price_source" not in row
    assert row["price_updated"] == "2027-01-01T10:00:00+00:00"
