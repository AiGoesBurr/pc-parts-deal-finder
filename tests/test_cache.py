import json
import os
import sys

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
