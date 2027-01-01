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
        "https://user:pass@fcm.googleapis.com/fcm/send/x",  # pragma: allowlist secret
        "https://fcm.googleapis.com.evil.example/fcm/send/x",
        "https://evil.example/fcm/send/x",
        "https://fcm.googleapis.com/fcm/send/x#fragment",
    ]
    for endpoint in bad:
        assert push._clean_subscription(_subscription(endpoint)) is None, endpoint
    assert push._clean_subscription(_subscription()) is not None


def test_push_rejects_multicast_and_reserved_addresses(monkeypatch):
    for address in (
        "224.0.0.1", "239.255.255.250", "ff02::1", "0.0.0.0",
        "fe80::1", "::ffff:127.0.0.1",
    ):
        assert push._is_public_address(address) is False, address
    assert push._is_public_address("142.250.1.1") is True
    assert push._is_public_address("2606:4700:4700::1111") is True
    monkeypatch.setattr(push, "_resolve_host", lambda host: ["224.0.0.1"])
    assert push._clean_subscription(_subscription()) is None


def test_push_malformed_store_is_not_overwritten(monkeypatch):
    monkeypatch.setattr(push.upstash, "configured", lambda: True)

    def corrupt(key):
        raise push.upstash.StoreReadError("invalid JSON")

    monkeypatch.setattr(push.upstash, "get_json_strict", corrupt)
    writes = []
    monkeypatch.setattr(
        push.upstash, "set_json", lambda key, value: writes.append(value)
    )
    assert push._load_strict() is None
    assert push.subscribe(_subscription()) is None
    assert push.unsubscribe(_subscription()["endpoint"]) is None
    assert writes == []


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
    monkeypatch.setattr(push, "_load_strict", lambda: [{
        "endpoint": "https://127.0.0.1:8443/internal-admin",
        "keys": {"p256dh": "p" * 20, "auth": "a" * 20},
    }])
    saved = []
    monkeypatch.setattr(
        push, "_save", lambda records: saved.append(records) or True
    )
    result = push.send([{"title": "Deal", "price": 1}], "https://pc-parts-an-deals.foo")
    assert result == {"ok": True, "sent": 0, "failed": 0, "removed": 1}
    assert calls == []
    assert saved == [[]]


def test_push_send_preserves_subscriptions_added_during_send(monkeypatch):
    calls = []

    class FakeWebPushException(Exception):
        pass

    fake = types.SimpleNamespace(
        WebPushException=FakeWebPushException,
        webpush=lambda **kwargs: calls.append(kwargs),
    )
    monkeypatch.setitem(sys.modules, "pywebpush", fake)
    monkeypatch.setattr(push, "enabled", lambda: True)
    first = {
        "endpoint": "https://fcm.googleapis.com/fcm/send/a",
        "keys": {"p256dh": "p" * 20, "auth": "a" * 20},
    }
    second = {
        "endpoint": "https://fcm.googleapis.com/fcm/send/b",
        "keys": {"p256dh": "p" * 20, "auth": "a" * 20},
    }
    loads = iter([[first], [first, second], [first, second], [first, second]])
    monkeypatch.setattr(push, "_load_strict", lambda: [dict(r) for r in next(loads)])
    saved = []
    monkeypatch.setattr(
        push, "_save", lambda records: saved.append(records) or True
    )
    result = push.send([{"title": "Deal", "price": 1}], "https://example.test")
    assert result["sent"] == 1
    assert len(saved) == 1
    assert {item["endpoint"] for item in saved[0]} == {
        first["endpoint"], second["endpoint"]
    }


def test_push_send_prefers_newer_concurrent_subscription(monkeypatch):
    calls = []

    class FakeWebPushException(Exception):
        pass

    fake = types.SimpleNamespace(
        WebPushException=FakeWebPushException,
        webpush=lambda **kwargs: calls.append(kwargs),
    )
    monkeypatch.setitem(sys.modules, "pywebpush", fake)
    monkeypatch.setattr(push, "enabled", lambda: True)
    endpoint = "https://fcm.googleapis.com/fcm/send/a"
    snapshot = {
        "endpoint": endpoint,
        "keys": {"p256dh": "old-p", "auth": "old-a"},
        "updated_at": 1,
    }
    current = {
        "endpoint": endpoint,
        "keys": {"p256dh": "new-p", "auth": "new-a"},
        "updated_at": 2,
    }
    monkeypatch.setattr(push, "_load_strict", lambda: [dict(current)])
    saved = []
    monkeypatch.setattr(
        push, "_save", lambda records: saved.append(records) or True
    )
    result = push.send([{"title": "Deal", "price": 1}], "https://example.test")
    assert result["sent"] == 1
    assert saved[0][0]["updated_at"] == 2
    assert saved[0][0]["keys"]["auth"] == "new-a"


def test_push_send_returns_503_when_store_is_unavailable(monkeypatch):
    monkeypatch.setenv("ALERT_CRON_TOKEN", "cron-secret")
    monkeypatch.setattr(push, "enabled", lambda: True)
    monkeypatch.setattr(
        push, "send",
        lambda deals, base_url: {
            "ok": False, "error": "push store is unavailable",
            "sent": 0, "failed": 0, "removed": 0,
        },
    )
    response = app.test_client().post(
        "/api/push/send", headers={"X-Alert-Token": "cron-secret"}
    )
    assert response.status_code == 503
    assert response.get_json()["ok"] is False


def test_push_api_and_send_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("SITE_URL", "https://example.com")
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
    # A repeat unsubscribe is idempotent, not a server error.
    missing = client.post(
        "/api/push/unsubscribe",
        json={"endpoint": "https://fcm.googleapis.com/fcm/send/test"},
    )
    assert missing.status_code == 200
    assert missing.get_json()["ok"] is True


def test_push_unsubscribe_write_failure_returns_non_success(
        tmp_path, monkeypatch):
    monkeypatch.setattr(push, "STORE_FILE", str(tmp_path / "push.json"))
    monkeypatch.setattr(push.upstash, "configured", lambda: False)
    assert push.subscribe(_subscription())
    monkeypatch.setattr(push, "_save", lambda records: False)
    endpoint = _subscription()["endpoint"]
    assert push.unsubscribe(endpoint) is None
    response = app.test_client().post(
        "/api/push/unsubscribe", json={"endpoint": endpoint},
    )
    assert response.status_code == 503
    assert response.get_json()["ok"] is False
    assert push.count() == 1
