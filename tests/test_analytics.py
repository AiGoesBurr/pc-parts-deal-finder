from urllib.parse import urlencode

import analytics
import app as app_module
from app import app


def test_analytics_counts_and_summarizes(tmp_path, monkeypatch):
    monkeypatch.setattr(analytics, "STORE_FILE", str(tmp_path / "analytics.json"))
    monkeypatch.setattr(analytics.upstash, "configured", lambda: False)
    analytics.track("outbound", "www.amazon.com", now=1_000_000)
    analytics.track("outbound", "www.amazon.com", now=1_000_001)
    analytics.track("search_miss", "threadripper", now=1_000_002)
    summary = analytics.summary(days=1, now=1_000_100)
    assert summary["events"]["outbound"]["www.amazon.com"] == 2
    assert summary["events"]["search_miss"]["threadripper"] == 1


def test_corrupt_analytics_store_skips_write(monkeypatch):
    monkeypatch.setattr(analytics.upstash, "configured", lambda: True)
    monkeypatch.setattr(analytics.upstash, "get", lambda key: "not-json")
    writes = []
    monkeypatch.setattr(
        analytics.upstash, "set_json",
        lambda key, value: writes.append(key),
    )
    analytics.track("audit", "test", now=1000)
    assert writes == []
    assert analytics.summary(days=1, now=1000)["events"] == {}


def test_signed_go_redirect_and_affiliate_tag(monkeypatch):
    monkeypatch.setenv("AMAZON_ASSOCIATE_TAG", "tag-20")
    monkeypatch.setattr(app_module.analytics, "track_async", lambda *args, **kwargs: None)
    client = app.test_client()
    target = "https://www.amazon.com/dp/B012345?tag=old-20"
    signed = app_module._signed_go_path(target)
    response = client.get(signed)
    assert response.status_code == 302
    location = response.headers["Location"]
    assert "tag-20" in location and "old-20" not in location

    bad = client.get("/go?u=" + target + "&sig=bad")
    assert bad.status_code == 400

    other = app_module._signed_go_path("https://www.newegg.com/p/N82E16819113877")
    response = client.get(other)
    assert response.status_code == 302
    assert response.headers["Location"] == "https://www.newegg.com/p/N82E16819113877"


def test_signed_go_redirect_accepts_previous_secret(monkeypatch):
    monkeypatch.setattr(app_module.analytics, "track_async", lambda *args, **kwargs: None)
    old_secret = b"previous-test-secret"
    monkeypatch.setattr(app_module, "_GO_SECRET_PREVIOUS", old_secret)
    target = "https://www.newegg.com/p/N82E16819113877"
    signature = app_module._go_signature(target, old_secret)
    client = app.test_client()
    response = client.get("/go?" + urlencode({"u": target, "sig": signature}))
    assert response.status_code == 302
    assert response.headers["Location"] == target

    assert client.get(
        "/go?" + urlencode({"u": target, "sig": app_module._go_signature(target)})
    ).status_code == 302
    assert client.get(
        "/go?" + urlencode({"u": target, "sig": "bad"})
    ).status_code == 400


def test_insights_endpoint_requires_token(monkeypatch):
    monkeypatch.setenv("RUM_TOKEN", "rum-secret")
    client = app.test_client()
    assert client.get("/api/insights").status_code == 403
    response = client.get(
        "/api/insights", headers={"X-Insights-Token": "rum-secret"}
    )
    assert response.status_code == 200
    assert "events" in response.get_json()
