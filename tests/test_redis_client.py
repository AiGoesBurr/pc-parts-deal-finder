import json

import pytest

from lib import redis as redis_client


def test_configured_requires_both_values(monkeypatch):
    monkeypatch.delenv("UPSTASH_REDIS_REST_URL", raising=False)
    monkeypatch.delenv("UPSTASH_REDIS_REST_TOKEN", raising=False)
    assert redis_client.configured() is False
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "https://example.upstash.io/")
    assert redis_client.configured() is False
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "token")
    assert redis_client.configured() is True


def test_ping_sends_bearer_token(monkeypatch):
    captured = {}

    class Response:
        status_code = 200

        def json(self):
            return {"result": "PONG"}

    def fake_request(method, url, **kwargs):
        captured.update(method=method, url=url, kwargs=kwargs)
        return Response()

    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "https://example.upstash.io/")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "secret")
    monkeypatch.setattr(redis_client.requests, "request", fake_request)

    assert redis_client.ping() == "PONG"
    assert captured["method"] == "GET"
    assert captured["url"] == "https://example.upstash.io/ping"
    assert captured["kwargs"]["headers"]["Authorization"] == "Bearer secret"


def test_json_helpers_roundtrip(monkeypatch):
    store = {}
    monkeypatch.setattr(redis_client, "set",
                        lambda key, value: store.__setitem__(key, value))
    monkeypatch.setattr(redis_client, "get", lambda key: store.get(key))

    redis_client.set_json("pcparts:test", {"ok": True, "items": [1, 2]})
    assert json.loads(store["pcparts:test"]) == {"ok": True, "items": [1, 2]}
    assert redis_client.get_json("pcparts:test") == {"ok": True, "items": [1, 2]}
    assert redis_client.get_json("missing") is None


def test_strict_json_helper_rejects_corrupt_values(monkeypatch):
    for raw in ("{not json", "", "null"):
        monkeypatch.setattr(redis_client, "get", lambda key, raw=raw: raw)
        with pytest.raises(redis_client.StoreReadError):
            redis_client.get_json_strict("pcparts:test")
    monkeypatch.setattr(redis_client, "get", lambda key: None)
    assert redis_client.get_json_strict("missing") is None


def test_unconfigured_request_raises(monkeypatch):
    monkeypatch.delenv("UPSTASH_REDIS_REST_URL", raising=False)
    monkeypatch.delenv("UPSTASH_REDIS_REST_TOKEN", raising=False)
    with pytest.raises(redis_client.RedisError):
        redis_client.ping()
