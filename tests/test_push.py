import sys
import types

import pytest

import push
from app import app


@pytest.fixture(autouse=True)
def _public_push_dns(monkeypatch):
    monkeypatch.setattr(push, "_resolve_host", lambda host: ["142.250.1.1"])


def _subscription(endpoint="https://fcm.googleapis.com/fcm/send/test"):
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
    assert push.unsubscribe("https://fcm.googleapis.com/fcm/send/test")
    assert push.count() == 0
    assert not push.subscribe({"endpoint": "http://insecure.example", "keys": {}})


def test_push_rejects_private_and_unlisted_endpoints():
    bad = [
        "http://fcm.googleapis.com/fcm/send/x",
        "https://127.0.0.1/fcm/send/x",
        "https://[::1]/fcm/send/x",
        "https://localhost/fcm/send/x",
        "https://169.254.169.254/fcm/send/x",
        "https://10.0.0.1/fcm/send/x",
        "https://192.168.1.1/fcm/send/x",
        "https://fcm.googleapis.com:8443/fcm/send/x",
        "https://user:pass@fcm.googleapis.com/fcm/send/x",
        "https://fcm.googleapis.com.evil.example/fcm/send/x",
        "https://evil.example/fcm/send/x",
        "https://fcm.googleapis.com/fcm/send/x#fragment",
    ]
    for endpoint in bad:
        assert push._clean_subscription(_subscription(endpoint)) is None, endpoint
    assert push._clean_subscription(_subscription()) is not None


def test_push_caps_subscriptions_per_client(monkeypatch, tmp_path):
    monkeypatch.setattr(push, "STORE_FILE", str(tmp_path / "push.json"))
    monkeypatch.setattr(push.upstash, "configured", lambda: False)
    for index in range(push.MAX_PER_CLIENT):
        assert push.subscribe(
            _subscription(f"https://fcm.googleapis.com/fcm/send/{index}"),
            client_key="203.0.113.9",
        )
    assert push.count() == push.MAX_PER_CLIENT
    assert not push.subscribe(
        _subscription("https://fcm.googleapis.com/fcm/send/extra"),
        client_key="203.0.113.9",
    )
    assert push.count() == push.MAX_PER_CLIENT
    assert push.subscribe(
        _subscription("https://fcm.googleapis.com/fcm/send/other"),
        client_key="203.0.113.10",
    )


def test_push_send_drops_private_endpoint(monkeypatch):
    calls = []

    class FakeWebPushException(Exception):
        pass

    fake = types.SimpleNamespace(
        WebPushException=FakeWebPushException,
        webpush=lambda **kwargs: calls.append(kwargs),
    )
    monkeypatch.setitem(sys.modules, "pywebpush", fake)
    monkeypatch.setattr(push, "enabled", lambda: True)
    monkeypatch.setattr(push, "_load", lambda: [{
        "endpoint": "https://127.0.0.1:8443/internal-admin",
        "keys": {"p256dh": "p" * 20, "auth": "a" * 20},
    }])
    saved = []
    monkeypatch.setattr(push, "_save", lambda records: saved.append(records))
    result = push.send([{"title": "Deal", "price": 1}], "https://pc-parts-an-deals.foo")
    assert result == {"ok": True, "sent": 0, "failed": 0, "removed": 1}
    assert calls == []
    assert saved == [[]]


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
        json={"endpoint": "https://fcm.googleapis.com/fcm/send/test"},
    )
    assert removed.status_code == 200
    assert push.count() == 0
