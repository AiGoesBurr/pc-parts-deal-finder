import deal_reports
import app as app_module
from app import app


def _configure(tmp_path, monkeypatch):
    monkeypatch.setattr(deal_reports, "STORE_FILE", str(tmp_path / "deal_reports.json"))
    monkeypatch.setattr(deal_reports.upstash, "configured", lambda: False)


def test_report_store_dedupes_and_returns_recent(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    report = {
        "link": "https://example.com/deal",
        "title": "Test deal",
        "source": "Example",
        "reason": "wrong_price",
        "details": "It was $10 cheaper",
    }
    assert deal_reports.add(report, now=1000) == "added"
    assert deal_reports.add(report, now=1001) == "duplicate"
    assert len(deal_reports.recent(10, now=1001)) == 1
    assert deal_reports.recent(10, now=1001)[0]["reason"] == "wrong_price"


def test_upstash_failure_is_negatively_cached(monkeypatch):
    monkeypatch.setattr(deal_reports.upstash, "configured", lambda: True)
    calls = []

    def broken(key):
        calls.append(key)
        raise RuntimeError("upstash unavailable")

    monkeypatch.setattr(deal_reports.upstash, "get_json_strict", broken)
    monkeypatch.setattr(
        deal_reports, "_FILTER_CACHE",
        {"at": 0.0, "words": ["cached"], "loaded": True, "refreshing": False, "generation": 0},
    )
    monkeypatch.setattr(
        deal_reports, "_HIDDEN_CACHE",
        {"at": 0.0, "links": set(), "loaded": True, "refreshing": False, "generation": 0},
    )
    for _ in range(20):
        assert deal_reports.custom_filters() == ["cached"]
    assert calls.count(deal_reports.FILTER_KEY) == 1
    for _ in range(20):
        assert deal_reports.hidden_links() == set()
    assert calls.count(deal_reports.HIDDEN_KEY) == 1


def test_moderation_dashboard_manages_filters_and_hidden_links(tmp_path, monkeypatch):
    import re as _re
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("MODERATION_USER", "moderator")
    monkeypatch.setenv("MODERATION_PASSWORD", "secret")
    client = app.test_client()
    denied = client.get("/admin/deal-reports")
    assert denied.status_code == 401
    assert denied.headers["Cache-Control"] == "no-store"
    assert denied.headers["X-Robots-Tag"] == "noindex"

    auth = {"Authorization": "Basic bW9kZXJhdG9yOnNlY3JldA=="}
    page = client.get("/admin/deal-reports", headers=auth)
    assert page.status_code == 200
    assert page.headers["Cache-Control"] == "no-store"
    assert page.headers["X-Robots-Tag"] == "noindex"
    html = page.get_data(as_text=True)
    assert "Deal moderation" in html
    token = _re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)

    no_token = client.post(
        "/admin/deal-reports",
        headers=auth,
        data={"action": "filter", "word": "Power Bank"},
    )
    assert no_token.status_code == 403
    assert no_token.headers["Cache-Control"] == "no-store"
    bad_token = client.post(
        "/admin/deal-reports",
        headers=auth,
        data={"action": "filter", "word": "Power Bank", "csrf_token": "wrong"},
    )
    assert bad_token.status_code == 403
    assert bad_token.headers["Cache-Control"] == "no-store"

    added = client.post(
        "/admin/deal-reports",
        headers=auth,
        data={"action": "filter", "word": "Power Bank", "csrf_token": token},
    )
    assert added.status_code == 302
    assert added.headers["Cache-Control"] == "no-store"
    assert added.headers["X-Robots-Tag"] == "noindex"
    assert deal_reports.matches_custom("TALIX Laptop Power Bank")
    assert "power bank" in deal_reports.custom_filters()

    hidden = client.post(
        "/admin/deal-reports",
        headers=auth,
        data={"action": "hide", "link": "https://example.com/bad-deal",
              "csrf_token": token},
    )
    assert hidden.status_code == 302
    assert "https://example.com/bad-deal" in deal_reports.hidden_links()
    assert app_module._is_pc_part("TALIX Laptop Power Bank") is False


def test_corrupt_store_blocks_moderation_writes(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(deal_reports.upstash, "configured", lambda: True)
    monkeypatch.setattr(
        deal_reports.upstash, "get", lambda key: "not-json"
    )
    monkeypatch.setattr(deal_reports, "HIDDEN_FILE", str(tmp_path / "hidden.json"))
    monkeypatch.setattr(deal_reports, "FILTER_FILE", str(tmp_path / "filters.json"))
    writes = []
    monkeypatch.setattr(
        deal_reports.upstash, "set_json",
        lambda key, value: writes.append(key),
    )
    deal_reports._HIDDEN_CACHE.update(at=0.0, links=set())
    deal_reports._FILTER_CACHE.update(at=0.0, words=[])
    assert deal_reports.add(
        {"link": "https://example.com/x", "reason": "other"}, now=1000
    ) == "unavailable"
    assert deal_reports.hide_link("https://example.com/x") is False
    assert deal_reports.add_filter("test") is False
    assert deal_reports.resolve("id") is False
    assert writes == []


def test_report_endpoint_validates_and_is_reviewable(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.delenv("DEAL_LINK_TOKEN", raising=False)
    monkeypatch.delenv("ALERT_CRON_TOKEN", raising=False)
    app_module._RATE_BUCKETS.clear()
    client = app.test_client()

    invalid = client.post(
        "/api/deals/report",
        json={"link": "javascript:alert(1)", "title": "Bad", "reason": "expired"},
    )
    assert invalid.status_code == 400
    assert client.get("/api/deal-reports").status_code == 403

    response = client.post(
        "/api/deals/report",
        json={
            "link": "https://example.com/deal",
            "title": "Test deal",
            "source": "Example",
            "reason": "expired",
            "details": "The listing is gone",
        },
    )
    assert response.status_code == 200
    assert response.get_json()["ok"] is True
    assert len(deal_reports.recent(10)) == 1

    duplicate = client.post(
        "/api/deals/report",
        json={
            "link": "https://example.com/deal",
            "title": "Test deal",
            "source": "Example",
            "reason": "expired",
            "details": "The listing is gone",
        },
    )
    assert duplicate.status_code == 200
    assert duplicate.get_json()["ok"] is True
    assert "already reported" in duplicate.get_json()["message"]
    assert len(deal_reports.recent(10)) == 1

    monkeypatch.setenv("DEAL_LINK_TOKEN", "link-secret")
    review = client.get(
        "/api/deal-reports", headers={"X-Deal-Link-Token": "link-secret"}
    )
    assert review.status_code == 200
    assert review.get_json()["reports"][0]["reason"] == "expired"
    app_module._RATE_BUCKETS.clear()
