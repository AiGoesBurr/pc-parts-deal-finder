import json

import deal_store


def test_deal_store_roundtrip(tmp_path):
    path = tmp_path / "deals_us.json.gz"
    payload = {
        "_saved_at": 123.0,
        "deals": [{"title": "Test GPU", "link": "https://example.com/gpu", "price": 499.99}],
        "sources": {"Newegg": {"count": 1, "error": None}},
    }
    deal_store.save(payload, path=path)
    assert path.exists()
    assert deal_store.load(path=path) == payload


def test_deal_store_corrupt_file(tmp_path):
    path = tmp_path / "deals_us.json.gz"
    path.write_bytes(b"not a gzip file")
    assert deal_store.load(path=path) == {}


def test_deal_store_plain_json_fallback(tmp_path):
    path = tmp_path / "deals_us.json"
    payload = {"deals": [], "sources": {}}
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert deal_store.load(path=str(path)) == payload


def test_deal_store_save_without_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    deal_store.save({"deals": [], "sources": {}}, path="deals.json.gz")
    assert (tmp_path / "deals.json.gz").exists()
