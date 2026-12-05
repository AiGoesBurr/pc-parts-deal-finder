import newsletter
from app import app


def test_newsletter_confirm_and_unsubscribe(tmp_path, monkeypatch):
    monkeypatch.setattr(newsletter, "STORE_FILE", str(tmp_path / "newsletter.json"))
    monkeypatch.setattr(newsletter.upstash, "configured", lambda: False)
    monkeypatch.setattr(newsletter, "enabled", lambda: True)
    sent = []
    monkeypatch.setattr(
        newsletter, "_send_email",
        lambda to, subject, body, text, token, base_url=None: sent.append(
            {"to": to, "token": token}
        ) or True,
    )
    client = app.test_client()
    response = client.post(
        "/newsletter/subscribe",
        data={"email": "Weekly@Example.com", "consent": "1"},
    )
    assert response.status_code == 200
    assert sent and sent[0]["to"] == "weekly@example.com"
    token = sent[0]["token"]
    assert client.get(f"/newsletter/confirm?token={token}").status_code == 200
    assert client.post("/newsletter/confirm", data={"token": token}).status_code == 200
    records = newsletter._load()
    assert records and records[0]["confirmed"] is True
    assert client.post("/newsletter/unsubscribe", data={"token": token}).status_code == 200
    assert newsletter._load() == []


def test_weekly_email_has_compliance_footer(monkeypatch):
    monkeypatch.setenv(
        "NEWSLETTER_POSTAL_ADDRESS", "123 Test Street, Testville, TS 12345"
    )
    monkeypatch.setenv("CONTACT_EMAIL", "compliance@example.test")
    body, text = newsletter._weekly_body(
        [{"title": "Test GPU deal", "price": 499.99}],
        "https://example.test",
        "token-123",
    )
    assert "Disclosure:" in body
    assert "commercial message" in body.lower()
    assert "123 Test Street" in body
    assert "newsletter/unsubscribe?token=token-123" in body
    assert "https://example.test/deals?q=Test%20GPU%20deal" in body
    assert "commercial message" in text.lower()
    assert "Unsubscribe: https://example.test/newsletter/unsubscribe?token=token-123" in text


def test_weekly_send_fails_closed_without_postal_address(tmp_path, monkeypatch):
    monkeypatch.setattr(newsletter, "STORE_FILE", str(tmp_path / "newsletter.json"))
    monkeypatch.setattr(newsletter.upstash, "configured", lambda: False)
    monkeypatch.delenv("NEWSLETTER_POSTAL_ADDRESS", raising=False)
    monkeypatch.setattr(
        newsletter,
        "_load",
        lambda: [{"email": "a@example.com", "confirmed": True, "token": "t"}],
    )
    result = newsletter.send_weekly([], "https://example.test")
    assert result["sent"] == 0
    assert "postal address" in result["error"]


def test_newsletter_rejects_missing_consent():
    response = app.test_client().post(
        "/newsletter/subscribe",
        data={"email": "a@example.com"},
    )
    assert response.status_code in (400, 503)


def test_newsletter_digest_requires_the_cron_token(tmp_path, monkeypatch):
    monkeypatch.setattr(newsletter, "STORE_FILE", str(tmp_path / "newsletter.json"))
    monkeypatch.setattr(newsletter.upstash, "configured", lambda: False)
    monkeypatch.setattr(newsletter, "enabled", lambda: True)
    monkeypatch.setattr(
        newsletter, "send_weekly",
        lambda deals, base_url: {"sent": 1, "failed": 0, "subscribers": 1},
    )
    monkeypatch.setenv("ALERT_CRON_TOKEN", "cron-secret")
    client = app.test_client()
    assert client.post("/api/newsletter/digest").status_code == 403
    response = client.post(
        "/api/newsletter/digest", headers={"X-Alert-Token": "cron-secret"},
    )
    assert response.status_code == 200
    assert response.get_json()["sent"] == 1


def test_newsletter_digest_returns_503_when_compliance_is_missing(monkeypatch):
    monkeypatch.setattr(newsletter, "enabled", lambda: True)
    monkeypatch.setattr(
        newsletter,
        "send_weekly",
        lambda deals, base_url: {
            "sent": 0,
            "failed": 0,
            "subscribers": 1,
            "error": "newsletter postal address is not configured",
        },
    )
    monkeypatch.setenv("ALERT_CRON_TOKEN", "cron-secret")
    response = app.test_client().post(
        "/api/newsletter/digest", headers={"X-Alert-Token": "cron-secret"},
    )
    assert response.status_code == 503
    assert response.get_json()["ok"] is False
