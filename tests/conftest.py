import pytest


@pytest.fixture(autouse=True)
def _isolate_upstash(monkeypatch):
    """Never let a developer .env cause tests to touch the real Upstash DB."""
    monkeypatch.delenv("UPSTASH_REDIS_REST_URL", raising=False)
    monkeypatch.delenv("UPSTASH_REDIS_REST_TOKEN", raising=False)


@pytest.fixture(autouse=True)
def _isolate_local_stores(tmp_path, monkeypatch):
    import alerts
    import analytics
    import deal_reports

    monkeypatch.setattr(analytics, "STORE_FILE", str(tmp_path / "analytics.json"))
    monkeypatch.setattr(deal_reports, "STORE_FILE", str(tmp_path / "deal_reports.json"))
    monkeypatch.setattr(alerts, "SUPPRESS_FILE", str(tmp_path / "suppressions.json"))
