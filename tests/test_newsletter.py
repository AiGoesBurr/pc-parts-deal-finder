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


def test_newsletter_suppress_removes_a_subscriber(tmp_path, monkeypatch):
    monkeypatch.setattr(newsletter, "STORE_FILE", str(tmp_path / "newsletter.json"))
    monkeypatch.setattr(newsletter.upstash, "configured", lambda: False)
    assert newsletter._save([{
        "email": "bounce@example.com", "token": "t", "confirmed": True
    }])
    assert newsletter.suppress("Bounce@Example.com") is True
    assert newsletter._load() == []
    assert newsletter.suppress("absent@example.com") is True


def test_newsletter_malformed_store_is_not_overwritten(monkeypatch):
    monkeypatch.setattr(newsletter.upstash, "configured", lambda: True)

    def corrupt(key):
        raise newsletter.upstash.StoreReadError("invalid JSON")

    monkeypatch.setattr(newsletter.upstash, "get_json_strict", corrupt)
    writes = []
    monkeypatch.setattr(
        newsletter.upstash, "set_json", lambda key, value: writes.append(value)
    )
    assert newsletter._load_strict() is None
    assert newsletter.subscribe("x@example.com", "https://example.com") is False
    assert newsletter.confirm("token") is None
    assert newsletter.unsubscribe("token") is False
    assert writes == []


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
