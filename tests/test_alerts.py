import json

import alerts


def _configure(tmp_path, monkeypatch):
    monkeypatch.setattr(alerts, "STORE_FILE", str(tmp_path / "alerts.json"))
    monkeypatch.setattr(alerts, "UPSTASH_URL", "")
    monkeypatch.setattr(alerts, "UPSTASH_TOKEN", None)
    monkeypatch.setattr(alerts, "RESEND_KEY", "test-key")
    monkeypatch.setattr(alerts, "FROM_EMAIL", "alerts@example.com")
    monkeypatch.setattr(alerts, "BASE_URL", "https://example.com")
    monkeypatch.setenv("ALERTS_ENABLED", "1")
    monkeypatch.delenv("RENDER", raising=False)


def test_enabled_requires_configuration(monkeypatch):
    monkeypatch.setenv("ALERTS_ENABLED", "0")
    assert not alerts.enabled()
    monkeypatch.setenv("ALERTS_ENABLED", "1")
    monkeypatch.setattr(alerts, "RESEND_KEY", "")
    monkeypatch.setattr(alerts, "FROM_EMAIL", "")
    assert not alerts.enabled()


def test_subscribe_confirm_unsubscribe_roundtrip(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(alerts, "_send", lambda *args, **kwargs: (sent.append(args), (True, ""))[1])

    ok, message = alerts.subscribe(
        "Test@Example.com", "cpu", "AMD Ryzen 7 9800X3D", 300, "us",
        "amd-ryzen-7-9800x3d", "https://example.com",
    )
    assert ok and message
    records = alerts._load_all()
    assert len(records) == 1
    record = records[0]
    assert record["email"] == "test@example.com"
    assert record["confirmed"] is False
    assert record["token"]
    assert sent

    assert alerts.confirm("missing") is None
    confirmed = alerts.confirm(record["token"])
    assert confirmed and confirmed["confirmed"] is True
    assert alerts.unsubscribe("missing") is False
    assert alerts.unsubscribe(record["token"]) is True
    assert alerts._load_all() == []


def test_subscribe_updates_existing_record(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(alerts, "_send", lambda *args, **kwargs: (True, ""))
    kwargs = dict(email="a@example.com", cat="gpu", name="RTX 5070",
                  region="us", slug="rtx-5070", base_url="https://example.com")
    assert alerts.subscribe(target=500, **kwargs)[0]
    assert alerts.subscribe(target=450, **kwargs)[0]
    records = alerts._load_all()
    assert len(records) == 1
    assert records[0]["target"] == 450


def test_confirmation_body_escapes_html(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    captured = {}
    def fake_send(email, subject, html_body, text_body, token, base_url=None):
        captured["html"] = html_body
        return True, ""
    monkeypatch.setattr(alerts, "_send", fake_send)
    record = {
        "email": "a@example.com", "name": "<script>alert(1)</script>",
        "target": 100, "token": "t", "cat": "cpu", "slug": "x",
    }
    assert alerts._send_confirmation(record, "https://example.com")[0]
    assert "&lt;script&gt;" in captured["html"]
    assert "<script>alert(1)</script>" not in captured["html"]


def test_run_sends_once_per_day_and_skips_above_target(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    alerts._save_all([
        {"token": "a", "email": "a@example.com", "cat": "cpu", "name": "A",
         "slug": "a", "target": 100, "region": "us", "confirmed": True,
         "last_sent": None},
        {"token": "b", "email": "b@example.com", "cat": "cpu", "name": "B",
         "slug": "b", "target": 100, "region": "us", "confirmed": True,
         "last_sent": None},
        {"token": "c", "email": "c@example.com", "cat": "cpu", "name": "C",
         "slug": "c", "target": 100, "region": "us", "confirmed": False},
    ])
    monkeypatch.setattr(alerts, "_send_alert", lambda record, price, base: (True, ""))
    prices = {"A": 90, "B": 150}
    result = alerts.run(lambda cat, name, region: prices.get(name), "https://example.com")
    assert result["checked"] == 2
    assert result["sent"] == 1
    assert result["failed"] == 0
    again = alerts.run(lambda cat, name, region: prices.get(name), "https://example.com")
    assert again["sent"] == 0


def test_upstash_storage_roundtrip(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    store = {}
    def fake_upstash(method, path, body=None):
        if path.startswith("set/"):
            store[path[4:]] = body
            return {"result": "OK"}
        return {"result": store.get(path[4:])}
    monkeypatch.setattr(alerts, "UPSTASH_URL", "https://upstash.example")
    monkeypatch.setattr(alerts, "UPSTASH_TOKEN", "token")
    monkeypatch.setattr(alerts, "_upstash", fake_upstash)
    records = [{"token": "t", "email": "a@example.com"}]
    alerts._save_all(records)
    assert alerts._load_all() == records
    assert alerts.storage_label() == "upstash"
