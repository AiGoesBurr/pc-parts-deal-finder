import monetization
import retailer_api


class _Response:
    status_code = 200
    headers = {"Content-Type": "application/json"}
    text = ""

    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def test_generic_feed_normalizes_json(monkeypatch):
    payload = {
        "items": [{
            "title": "AMD Ryzen 7 9800X3D",
            "url": "https://example.com/cpu",
            "salePrice": "479.99",
            "regularPrice": "499.99",
            "image": "https://example.com/cpu.jpg",
            "description": "8-core gaming CPU",
        }, {
            "title": "Bad row",
            "url": "javascript:alert(1)",
        }]
    }
    monkeypatch.setenv("RETAILER_FEED_URLS", "Example Feed|https://feeds.example.test/pc.json")
    monkeypatch.setattr(
        retailer_api.requests, "get",
        lambda *args, **kwargs: _Response(payload),
    )
    candidates, sources = retailer_api.fetch_all()
    assert len(candidates) == 1
    assert candidates[0]["title"] == "AMD Ryzen 7 9800X3D"
    assert candidates[0]["price"] == 479.99
    assert sources["Example Feed"]["count"] == 1
    assert sources["Example Feed"]["error"] is None


def test_affiliate_params_and_revenue_estimate(monkeypatch):
    monkeypatch.setenv(
        "AFFILIATE_PARAMS",
        '{"www.newegg.com": {"cm_mmc": "affiliate-_-pcparts"}}',
    )
    url = monetization.apply_affiliate_params(
        "https://www.newegg.com/p/pl?d=ssd&cm_mmc=old"
    )
    assert "cm_mmc=affiliate-_-pcparts" in url
    assert "cm_mmc=old" not in url

    monkeypatch.setenv(
        "AFFILIATE_EPC",
        '{"www.newegg.com": 1.5, "www.amazon.com": 2.0}',
    )
    summary = monetization.revenue_summary({
        "outbound": {"www.newegg.com": 10, "www.amazon.com": 5}
    }, days=7)
    assert summary["clicks"] == 15
    assert summary["estimated_revenue"] == 25.0
    assert summary["retailers"][0]["retailer"] == "www.newegg.com"


def test_sponsored_deal_is_opt_in(monkeypatch):
    monkeypatch.delenv("SPONSORED_DEAL_URL", raising=False)
    assert monetization.sponsored_deal() is None
    monkeypatch.setenv("SPONSORED_DEAL_URL", "https://example.com/offer")
    monkeypatch.setenv("SPONSORED_DEAL_TITLE", "A clearly labeled offer")
    monkeypatch.setenv("SPONSORED_DEAL_PRICE", "99.99")
    deal = monetization.sponsored_deal()
    assert deal["label"] == "Sponsored"
    assert deal["price"] == 99.99
