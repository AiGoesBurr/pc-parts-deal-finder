import json
import time

import deal_verify
import app as app_module
from app import app


def test_extract_price_from_json_ld_and_meta():
    page = """
    <html><head>
    <meta property="product:price:amount" content="499.99">
    <script type="application/ld+json">
      {"@type":"Product","offers":{"@type":"Offer","price":"479.99"}}
    </script></head></html>
    """
    assert deal_verify.extract_price(page) == 479.99


def test_verify_marks_material_price_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(deal_verify, "STORE_FILE", str(tmp_path / "checks.json"))
    monkeypatch.setattr(deal_verify, "upstash_configured", lambda: False)
    deal_verify._CACHE.update(at=0.0, checks={})
    monkeypatch.setattr(
        deal_verify, "fetch_price",
        lambda url: ("ok", 599.99 if "changed" in url else 99.0),
    )
    deals = [
        {"title": "Changed", "link": "https://www.newegg.com/p/changed",
         "source": "Newegg", "price": 499.99},
        {"title": "Same", "link": "https://www.newegg.com/p/same",
         "source": "Newegg", "price": 100.0},
    ]
    result = deal_verify.check_deals(deals, limit=10, now=int(time.time()))
    assert result["checked"] == 2
    assert result["changed"] == 1
    checks = deal_verify.load_checks()
    assert checks["https://www.newegg.com/p/changed"]["changed"] is True
    assert checks["https://www.newegg.com/p/same"]["changed"] is False


def test_corrupt_price_check_store_skips_write(tmp_path, monkeypatch):
    monkeypatch.setattr(deal_verify, "STORE_FILE", str(tmp_path / "checks.json"))
    monkeypatch.setattr(deal_verify, "upstash_configured", lambda: True)
    monkeypatch.setattr("lib.redis.get", lambda key: "not-json")
    writes = []
    monkeypatch.setattr(
        deal_verify, "upstash_set_json",
        lambda key, value: writes.append(key),
    )
    deal_verify._CACHE.update(at=0.0, checks={})
    result = deal_verify.check_deals([], now=1000)
    assert result["error"]
    assert writes == []


def test_price_check_endpoint_requires_token(monkeypatch):
    monkeypatch.delenv("DEAL_LINK_TOKEN", raising=False)
    monkeypatch.delenv("ALERT_CRON_TOKEN", raising=False)
    client = app.test_client()
    assert client.post("/api/deal-prices/check").status_code == 403
    monkeypatch.setenv("DEAL_LINK_TOKEN", "link-secret")
    monkeypatch.setattr(app_module.deal_verify, "check_deals", lambda deals, limit: {
        "checked": 0, "changed": 0, "statuses": {},
    })
    response = client.post(
        "/api/deal-prices/check", headers={"X-Deal-Link-Token": "link-secret"}
    )
    assert response.status_code == 200
    assert response.get_json()["ok"] is True
