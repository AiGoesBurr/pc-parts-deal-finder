import cache
import scrapers.passmark as passmark
import scrapers.pcpp as pcpp
import scrapers.prebuilt as prebuilt


def test_scrape_keeps_last_good_rows_when_source_shrinks(monkeypatch):
    old = {
        "cpus": [
            {"name": f"CPU {i}", "price": 100 + i, "mark": 1000 + i}
            for i in range(10)
        ],
        "_saved_at": 1,
    }
    monkeypatch.setattr(cache, "load_cache", lambda region="us": old)
    monkeypatch.setattr(cache, "_fx_rate", lambda region: 1.0)
    monkeypatch.setattr(cache, "_load_history", lambda region="us": [])
    monkeypatch.setattr(cache, "_save_history", lambda history, region="us": None)
    monkeypatch.setattr(
        passmark, "scrape_cpus",
        lambda: [{"name": "CPU 0", "price": 100, "mark": 1000}],
    )
    monkeypatch.setattr(passmark, "scrape_gpus", lambda: [])
    monkeypatch.setattr(pcpp, "scrape_parts", lambda region="us": {})
    monkeypatch.setattr(pcpp, "scrape_cpu_cores", lambda region="us": [])
    monkeypatch.setattr(pcpp, "scrape_gpu_specs", lambda region="us": [])
    monkeypatch.setattr(prebuilt, "scrape_prebuilts", lambda: [])

    saved = {}
    monkeypatch.setattr(
        cache, "save_cache", lambda payload, region="us": saved.update(payload)
    )
    cache._do_scrape("us")
    assert len(saved["cpus"]) == 10
    assert "cpus" in saved["_kept_previous"]


def test_scrape_records_source_failure(monkeypatch):
    old = {"cpus": [], "gpus": [], "_saved_at": 1}
    monkeypatch.setattr(cache, "load_cache", lambda region="us": old)
    monkeypatch.setattr(cache, "_fx_rate", lambda region: 1.0)
    monkeypatch.setattr(cache, "_load_history", lambda region="us": [])
    monkeypatch.setattr(cache, "_save_history", lambda history, region="us": None)
    monkeypatch.setattr(
        passmark, "scrape_cpus",
        lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    monkeypatch.setattr(passmark, "scrape_gpus", lambda: [])
    monkeypatch.setattr(pcpp, "scrape_parts", lambda region="us": {})
    monkeypatch.setattr(pcpp, "scrape_cpu_cores", lambda region="us": [])
    monkeypatch.setattr(pcpp, "scrape_gpu_specs", lambda region="us": [])
    monkeypatch.setattr(prebuilt, "scrape_prebuilts", lambda: [])

    saved = {}
    monkeypatch.setattr(
        cache, "save_cache", lambda payload, region="us": saved.update(payload)
    )
    cache._do_scrape("us")
    assert saved["cpus"] == []
    assert "boom" in saved["cpu_error"]
