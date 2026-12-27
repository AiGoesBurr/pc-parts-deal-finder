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
    import deal_verify
    import accounts
    import newsletter
    import push

    monkeypatch.setattr(analytics, "STORE_FILE", str(tmp_path / "analytics.json"))
    monkeypatch.setattr(deal_reports, "STORE_FILE", str(tmp_path / "deal_reports.json"))
    monkeypatch.setattr(deal_reports, "HIDDEN_FILE", str(tmp_path / "hidden_deals.json"))
    monkeypatch.setattr(deal_reports, "FILTER_FILE", str(tmp_path / "custom_deal_filters.json"))
    monkeypatch.setattr(deal_verify, "STORE_FILE", str(tmp_path / "deal_price_checks.json"))
    monkeypatch.setattr(accounts, "STORE_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.setattr(newsletter, "STORE_FILE", str(tmp_path / "newsletter.json"))
    monkeypatch.setattr(push, "STORE_FILE", str(tmp_path / "push.json"))
    monkeypatch.setattr(alerts, "SUPPRESS_FILE", str(tmp_path / "suppressions.json"))
    deal_reports._HIDDEN_CACHE.clear()
    deal_reports._HIDDEN_CACHE.update(
        at=0.0, links=set(), loaded=False, refreshing=False, generation=0,
    )
    deal_reports._FILTER_CACHE.clear()
    deal_reports._FILTER_CACHE.update(
        at=0.0, words=[], loaded=False, refreshing=False, generation=0,
    )
    deal_verify._CACHE.clear()
    deal_verify._CACHE.update(at=0.0, checks={}, refreshing=False, generation=0)
    try:
        import app as app_module
        app_module._RATE_BUCKETS.clear()
    except Exception:
        pass
