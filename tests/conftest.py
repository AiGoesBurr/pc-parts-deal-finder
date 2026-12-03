import pytest


@pytest.fixture(autouse=True)
def _isolate_upstash(monkeypatch):
    """Never let a developer .env cause tests to touch the real Upstash DB."""
    monkeypatch.delenv("UPSTASH_REDIS_REST_URL", raising=False)
    monkeypatch.delenv("UPSTASH_REDIS_REST_TOKEN", raising=False)
