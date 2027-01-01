import newsletter
from app import app


def test_newsletter_confirm_and_unsubscribe(tmp_path, monkeypatch):
    monkeypatch.setenv("SITE_URL", "https://example.com")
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


def test_newsletter_suppress_removes_a_subscriber_and_blocks_resubscribe(tmp_path, monkeypatch):
    monkeypatch.setattr(newsletter, "STORE_FILE", str(tmp_path / "newsletter.json"))
    monkeypatch.setattr(newsletter.upstash, "configured", lambda: False)
    sent = []
    monkeypatch.setattr(
        newsletter, "_send_email",
        lambda to, subject, body, text, token, base_url=None: sent.append(to) or True,
    )
    assert newsletter._save([{
        "email": "bounce@example.com", "token": "t", "confirmed": True
    }])
    assert newsletter.suppress("Bounce@Example.com") is True
    assert newsletter._load() == []
    assert newsletter.subscribe("bounce@example.com", "https://example.com") is False
    assert sent == []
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
    assert newsletter.lookup("token") is newsletter.STORAGE_ERROR
    assert newsletter.confirm("token") is newsletter.STORAGE_ERROR
    assert newsletter.unsubscribe("token") is None
    assert writes == []


def test_newsletter_rejects_missing_consent():
    response = app.test_client().post(
        "/newsletter/subscribe",
        data={"email": "a@example.com"},
    )
    assert response.status_code in (400, 503)


def test_newsletter_confirmation_is_throttled_per_address(tmp_path, monkeypatch):
    monkeypatch.setattr(newsletter, "STORE_FILE", str(tmp_path / "newsletter.json"))
    monkeypatch.setattr(newsletter.upstash, "configured", lambda: False)
    monkeypatch.setattr(newsletter, "EMAIL_CONFIRMATIONS_PER_DAY", 2)
    monkeypatch.setattr(newsletter, "EMAIL_CONFIRMATION_COOLDOWN", 0)
    sent = []
    monkeypatch.setattr(
        newsletter, "_send_email",
        lambda to, subject, body, text, token, base_url=None: sent.append(token) or True,
    )
    assert newsletter.subscribe("a@example.com", "https://example.com") is True
    assert newsletter.subscribe("a@example.com", "https://example.com") is True
    assert len(sent) == 2
    token = newsletter._load()[0]["token"]
    assert newsletter.subscribe(
        "a@example.com", "https://example.com"
    ) == "throttled"
    assert len(sent) == 2
    assert newsletter._load()[0]["token"] == token


def test_failed_newsletter_send_does_not_consume_cooldown(tmp_path, monkeypatch):
    monkeypatch.setattr(newsletter, "STORE_FILE", str(tmp_path / "newsletter.json"))
    monkeypatch.setattr(newsletter.upstash, "configured", lambda: False)
    sent = []
    outcome = [False, True]

    def fake_send(to, subject, body, text, token, base_url=None):
        sent.append(token)
        return outcome.pop(0)

    monkeypatch.setattr(newsletter, "_send_email", fake_send)
    assert newsletter.subscribe("retry@example.com", "https://example.com") is False
    assert newsletter._load() == []
    assert len(sent) == 1
    assert newsletter.subscribe("retry@example.com", "https://example.com") is True
    assert len(sent) == 2
    records = newsletter._load()
    assert len(records) == 1
    assert records[0]["token"] == sent[-1]


def test_newsletter_route_reports_throttle_distinctly(tmp_path, monkeypatch):
    import app as app_module
    monkeypatch.setenv("SITE_URL", "https://example.com")
    app_module._RATE_BUCKETS.clear()
    monkeypatch.setattr(newsletter, "STORE_FILE", str(tmp_path / "newsletter.json"))
    monkeypatch.setattr(newsletter.upstash, "configured", lambda: False)
    monkeypatch.setattr(newsletter, "enabled", lambda: True)
    sent = []
    monkeypatch.setattr(
        newsletter, "_send_email",
        lambda to, subject, body, text, token, base_url=None: sent.append(token) or True,
    )
    client = app.test_client()
    data = {"email": "wait@example.com", "consent": "1"}
    first = client.post("/newsletter/subscribe", data=data)
    assert first.status_code == 200
    assert "Check your inbox" in first.get_data(as_text=True)
    second = client.post("/newsletter/subscribe", data=data)
    assert second.status_code == 429
    html = second.get_data(as_text=True)
    assert "Please wait" in html and "wait a few minutes" in html
    assert "Check your inbox" not in html
    assert len(sent) == 1


def test_weekly_newsletter_includes_unsubscribe_and_postal_address(
        tmp_path, monkeypatch):
    monkeypatch.setattr(newsletter, "STORE_FILE", str(tmp_path / "newsletter.json"))
    monkeypatch.setattr(newsletter.upstash, "configured", lambda: False)
    monkeypatch.setenv("NEWSLETTER_POSTAL_ADDRESS", "123 Test Street, Testville")
    assert newsletter._save([
        {"email": "a@example.com", "token": "t1", "confirmed": True},
        {"email": "b@example.com", "token": "t2", "confirmed": True},
    ])
    captured = []

    def fake_send(to, subject, body, text, token, base_url=None):
        captured.append({
            "to": to, "body": body, "text": text, "token": token,
        })
        return True

    monkeypatch.setattr(newsletter, "_send_email", fake_send)
    result = newsletter.send_weekly(
        [{"title": "Deal", "link": "https://example.com/d", "price": 10}],
        "https://example.com",
    )
    assert result["sent"] == 2 and result["failed"] == 0
    assert len(captured) == 2
    for message in captured:
        url = (
            "https://example.com/newsletter/unsubscribe?token="
            + message["token"]
        )
        assert url in message["body"]
        assert url in message["text"]
        assert "123 Test Street, Testville" in message["body"]
        assert "123 Test Street, Testville" in message["text"]
        assert ">Unsubscribe</a>" in message["body"]
        assert "Unsubscribe:" in message["text"]


def test_newsletter_send_keeps_list_unsubscribe_header(monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("ALERT_FROM_EMAIL", "deals@example.com")
    captured = {}

    class FakeResponse:
        status_code = 200

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update(json)
        return FakeResponse()

    monkeypatch.setattr(newsletter.requests, "post", fake_post)
    assert newsletter._send_email(
        "a@example.com", "Subject", "<p>Body</p>", "Body", "tok",
        "https://example.com",
    )
    assert captured["headers"]["List-Unsubscribe"] == (
        "<https://example.com/newsletter/unsubscribe?token=tok>"
    )
    assert "List-Unsubscribe-Post" in captured["headers"]


def test_newsletter_subscribe_does_not_hold_lock_during_upstash_calls(
        tmp_path, monkeypatch):
    monkeypatch.setattr(newsletter, "STORE_FILE", str(tmp_path / "newsletter.json"))
    monkeypatch.setattr(newsletter.upstash, "configured", lambda: True)
    lock_checks = []

    def check_lock():
        acquired = newsletter._LOCK.acquire(blocking=False)
        lock_checks.append(acquired)
        if acquired:
            newsletter._LOCK.release()

    def get_json_strict(key):
        return []

    def set_json(key, value):
        check_lock()

    monkeypatch.setattr(newsletter.upstash, "get_json_strict", get_json_strict)
    monkeypatch.setattr(newsletter.upstash, "set_json", set_json)
    monkeypatch.setattr(
        newsletter, "_send_email",
        lambda to, subject, body, text, token, base_url=None: True,
    )
    assert newsletter.subscribe("a@example.com", "https://example.com") is True
    assert lock_checks and all(lock_checks)


def test_newsletter_empty_tokens_are_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(newsletter, "STORE_FILE", str(tmp_path / "newsletter.json"))
    monkeypatch.setattr(newsletter.upstash, "configured", lambda: False)
    assert newsletter._save([{
        "email": "empty@example.com", "token": "", "confirmed": False,
        "created_at": newsletter.time.time(),
    }])
    assert newsletter.confirm("") is None
    assert newsletter.unsubscribe("") is False
    assert len(newsletter._load()) == 1


def test_newsletter_weekly_send_does_not_hold_lock(tmp_path, monkeypatch):
    import threading
    monkeypatch.setattr(newsletter, "STORE_FILE", str(tmp_path / "newsletter.json"))
    monkeypatch.setattr(newsletter.upstash, "configured", lambda: False)
    assert newsletter._save([
        {"email": "a@example.com", "token": "t1", "confirmed": True},
        {"email": "b@example.com", "token": "t2", "confirmed": True},
    ])
    captured = []

    def fake_send(to, subject, body, text, token, base_url=None):
        result = []
        def grab():
            acquired = newsletter._LOCK.acquire(blocking=False)
            result.append(acquired)
            if acquired:
                newsletter._LOCK.release()
        t = threading.Thread(target=grab)
        t.start()
        t.join(timeout=1)
        captured.append(result)
        return True

    monkeypatch.setattr(newsletter, "_send_email", fake_send)
    result = newsletter.send_weekly(
        [{"title": "Deal", "link": "https://example.com", "price": 10}],
        "https://example.com",
    )
    assert result["sent"] == 2 and result["failed"] == 0
    assert captured == [[True], [True]]
    assert all(record.get("last_sent") for record in newsletter._load())


def test_newsletter_digest_requires_the_cron_token(tmp_path, monkeypatch):
    monkeypatch.setenv("SITE_URL", "https://example.com")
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
