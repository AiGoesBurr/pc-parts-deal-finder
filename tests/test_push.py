import push
from app import app


def _subscription(endpoint="https://push.example.test/abc"):
    return {
        "endpoint": endpoint,
        "keys": {"p256dh": "p" * 20, "auth": "a" * 20},
    }


def test_push_subscription_store(monkeypatch, tmp_path):
    monkeypatch.setattr(push, "STORE_FILE", str(tmp_path / "push.json"))
    monkeypatch.setattr(push.upstash, "configured", lambda: False)
    assert push.subscribe(_subscription(), region="us", topics=["deals"])
    assert push.count() == 1
    assert push.subscribe(_subscription(), region="uk")  # updates, no duplicate
    assert push.count() == 1
    assert push.unsubscribe("https://push.example.test/abc")
    assert push.count() == 0
    assert not push.subscribe({"endpoint": "http://insecure.example", "keys": {}})


def test_push_api_and_send_endpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(push, "STORE_FILE", str(tmp_path / "push.json"))
    monkeypatch.setattr(push.upstash, "configured", lambda: False)
    monkeypatch.setattr(push, "enabled", lambda: True)
    monkeypatch.setattr(push, "public_key", lambda: "test-key")
    client = app.test_client()
    key = client.get("/api/push/key")
    assert key.status_code == 200
    assert key.get_json()["publicKey"] == "test-key"

    subscribed = client.post(
        "/api/push/subscribe",
        json={"subscription": _subscription(), "region": "us"},
    )
    assert subscribed.status_code == 200
    assert push.count() == 1

    monkeypatch.setenv("ALERT_CRON_TOKEN", "cron-secret")
    sent = []
    monkeypatch.setattr(
        push, "send",
        lambda deals, base_url: sent.append(base_url) or {
            "ok": True, "sent": 1, "failed": 0, "removed": 0
        },
    )
    assert client.post("/api/push/send").status_code == 403
    response = client.post("/api/push/send", headers={"X-Alert-Token": "cron-secret"})
    assert response.status_code == 200
    assert response.get_json()["sent"] == 1
    assert sent

    removed = client.post(
        "/api/push/unsubscribe",
        json={"endpoint": "https://push.example.test/abc"},
    )
    assert removed.status_code == 200
    assert push.count() == 0
