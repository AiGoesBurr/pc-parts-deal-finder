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
    assert cleaned["memory"] == "not-a-list"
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
