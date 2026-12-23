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


def test_deal_store_remote_roundtrip_and_fallbacks(tmp_path, monkeypatch):
    stored = {}
    monkeypatch.setattr(deal_store.upstash, "configured", lambda: True)
    monkeypatch.setattr(
        deal_store.upstash, "set",
        lambda key, value: stored.__setitem__(key, value),
    )
    monkeypatch.setattr(deal_store.upstash, "get", lambda key: stored.get(key))
    path = tmp_path / "deals_us.json.gz"
    payload = {"_saved_at": 1.0, "deals": [{"title": "Remote GPU"}], "sources": {}}

    deal_store.save(payload, path=path, remote=True)
    assert path.exists()
    assert stored["pcparts:deals:us"].startswith("gz:")
    assert deal_store.load(path=path, remote=True) == payload

    # A broken remote read must fall back to the local snapshot and flag the failure.
    def broken_get(key):
        raise RuntimeError("upstash unavailable")

    monkeypatch.setattr(deal_store.upstash, "get", broken_get)
    loaded, remote_failed = deal_store.load_with_status(path=path, remote=True)
    assert loaded == payload and remote_failed is True

    # A failed remote write must not prevent the local snapshot from working.
    monkeypatch.setattr(
        deal_store.upstash, "set",
        lambda key, value: (_ for _ in ()).throw(RuntimeError("upstash unavailable")),
    )
    deal_store.save(payload, path=path, remote=True)
    assert deal_store.load(path=path) == payload


def test_deal_store_remote_write_can_be_disabled_for_fallback_snapshots(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(deal_store.upstash, "configured", lambda: True)
    monkeypatch.setattr(
        deal_store.upstash, "set",
        lambda key, value: calls.append(key),
    )
    path = tmp_path / "deals_us.json.gz"
    payload = {"_saved_at": 1.0, "deals": [{"title": "Fallback"}], "sources": {}}
    deal_store.save(payload, path=path, remote=False)
    assert path.exists()
    assert calls == []
    assert deal_store.load(path=path) == payload


def test_deal_store_rejects_corrupt_remote_payload(tmp_path, monkeypatch):
    monkeypatch.setattr(deal_store.upstash, "configured", lambda: True)
    monkeypatch.setattr(deal_store.upstash, "get", lambda key: "not-json")
    path = tmp_path / "deals_us.json.gz"
    payload = {"deals": [{"title": "Local fallback"}], "sources": {}}
    deal_store.save(payload, path=path, remote=False)
    assert deal_store.load(path=path, remote=True) == payload
