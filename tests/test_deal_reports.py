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
    assert deal_reports.add(report, now=1000)
    assert not deal_reports.add(report, now=1001)
    assert len(deal_reports.recent(10, now=1001)) == 1
    assert deal_reports.recent(10, now=1001)[0]["reason"] == "wrong_price"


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

    monkeypatch.setenv("DEAL_LINK_TOKEN", "link-secret")
    review = client.get(
        "/api/deal-reports", headers={"X-Deal-Link-Token": "link-secret"}
    )
    assert review.status_code == 200
    assert review.get_json()["reports"][0]["reason"] == "expired"
    app_module._RATE_BUCKETS.clear()
