import json

import alerts


def _configure(tmp_path, monkeypatch):
    monkeypatch.setattr(alerts, "STORE_FILE", str(tmp_path / "alerts.json"))
    monkeypatch.setattr(alerts.upstash, "configured", lambda: False)
    monkeypatch.setattr(alerts, "RESEND_KEY", "test-key")
    monkeypatch.setattr(alerts, "FROM_EMAIL", "alerts@example.com")
    monkeypatch.setattr(alerts, "BASE_URL", "https://example.com")
    monkeypatch.setenv("ALERTS_ENABLED", "1")
    monkeypatch.delenv("RENDER", raising=False)


def test_token_comparison_handles_missing_and_mismatched_values():
    assert alerts._token_equal("abc123", "abc123")
    assert not alerts._token_equal("abc123", "abc124")
    assert not alerts._token_equal(None, "abc123")
    assert not alerts._token_equal(None, None)
    assert not alerts._token_equal("abc123", "")


def test_enabled_requires_configuration(monkeypatch):
    monkeypatch.setenv("ALERTS_ENABLED", "0")
    assert not alerts.enabled()
    monkeypatch.setenv("ALERTS_ENABLED", "1")
    monkeypatch.setattr(alerts, "RESEND_KEY", "")
    monkeypatch.setattr(alerts, "FROM_EMAIL", "")
    assert not alerts.enabled()


def test_subscribe_confirm_unsubscribe_roundtrip(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(alerts, "_send", lambda *args, **kwargs: (sent.append(args), (True, ""))[1])

    ok, message = alerts.subscribe(
        "Test@Example.com", "cpu", "AMD Ryzen 7 9800X3D", 300, "us",
        "amd-ryzen-7-9800x3d", "https://example.com",
    )
    assert ok and message
    records = alerts._load_all()
    assert len(records) == 1
    record = records[0]
    assert record["email"] == "test@example.com"
    assert record["confirmed"] is False
    assert record["token"]
    assert sent

    assert alerts.confirm("missing") is None
    confirmed = alerts.confirm(record["token"])
    assert confirmed and confirmed["confirmed"] is True
    assert alerts.unsubscribe("missing") is False
    assert alerts.unsubscribe(record["token"]) is True
    assert alerts._load_all() == []


def test_subscribe_updates_existing_record(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(alerts, "CONFIRMATION_COOLDOWN", 0)
    monkeypatch.setattr(alerts, "EMAIL_CONFIRMATION_COOLDOWN", 0)
    monkeypatch.setattr(alerts, "_send", lambda *args, **kwargs: (True, ""))
    kwargs = dict(email="a@example.com", cat="gpu", name="RTX 5070",
                  region="us", slug="rtx-5070", base_url="https://example.com")
    assert alerts.subscribe(target=500, **kwargs)[0]
    assert alerts.subscribe(target=450, **kwargs)[0]
    records = alerts._load_all()
    assert len(records) == 1
    assert records[0]["target"] == 450


def test_unconfirmed_alert_resubmit_inside_cooldown_keeps_target_and_token(
        tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(
        alerts, "_send",
        lambda *args, **kwargs: (sent.append(args), (True, ""))[1],
    )
    kwargs = dict(email="a@example.com", cat="gpu", name="RTX 5070",
                  region="us", slug="rtx-5070", base_url="https://example.com")
    assert alerts.subscribe(target=500, **kwargs)[0]
    before = alerts._load_all()[0]
    ok, message = alerts.subscribe(target=450, **kwargs)
    assert ok and "recently" in message
    after = alerts._load_all()[0]
    assert after["target"] == 500
    assert after["token"] == before["token"]
    assert after["confirmed"] is False
    assert len(sent) == 1


def test_alert_subscribe_does_not_hold_lock_during_upstash_calls(
        tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(alerts.upstash, "configured", lambda: True)
    store = {}
    lock_checks = []

    def check_lock():
        acquired = alerts._LOCK.acquire(blocking=False)
        lock_checks.append(acquired)
        if acquired:
            alerts._LOCK.release()

    def get(key):
        check_lock()
        return store.get(key)

    def get_json_strict(key):
        check_lock()
        return [] if key == alerts.SUPPRESS_KEY else None

    def put(key, value):
        check_lock()
        store[key] = value

    def put_json(key, value):
        check_lock()
        store[key] = json.dumps(value)

    monkeypatch.setattr(alerts.upstash, "get", get)
    monkeypatch.setattr(alerts.upstash, "get_json_strict", get_json_strict)
    monkeypatch.setattr(alerts.upstash, "set", put)
    monkeypatch.setattr(alerts.upstash, "set_json", put_json)
    monkeypatch.setattr(
        alerts, "_send_confirmation", lambda record, base_url: (True, "")
    )
    ok, message = alerts.subscribe(
        "a@example.com", "gpu", "RTX 5070", 500, "us", "rtx-5070",
        "https://example.com",
    )
    assert ok
    assert lock_checks and all(lock_checks)


def test_confirmed_alert_update_requires_reconfirmation(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(
        alerts, "_send",
        lambda *args, **kwargs: (sent.append(args), (True, ""))[1],
    )
    monkeypatch.setattr(alerts, "CONFIRMATION_COOLDOWN", 0)
    monkeypatch.setattr(alerts, "EMAIL_CONFIRMATION_COOLDOWN", 0)
    kwargs = dict(email="a@example.com", cat="gpu", name="RTX 5070",
                  region="us", slug="rtx-5070", base_url="https://example.com")
    assert alerts.subscribe(target=500, **kwargs)[0]
    record = alerts._load_all()[0]
    assert alerts.confirm(record["token"])
    old_token = record["token"]
    assert alerts.subscribe(target=900, **kwargs)[0]
    updated = alerts._load_all()[0]
    # The confirmed target stays active until the pending address link is confirmed.
    assert updated["target"] == 500
    assert updated["confirmed"] is True
    assert updated["token"] == old_token
    assert updated["pending_target"] == 900
    pending_token = updated["pending_token"]
    confirmed = alerts.confirm(pending_token)
    assert confirmed and confirmed["target"] == 900 and confirmed["confirmed"] is True
    assert "pending_token" not in alerts._load_all()[0]
    assert len(sent) == 2


def test_confirmed_alert_resubmit_inside_cooldown_keeps_alert(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(
        alerts, "_send",
        lambda *args, **kwargs: (sent.append(args), (True, ""))[1],
    )
    kwargs = dict(email="a@example.com", cat="gpu", name="RTX 5070",
                  region="us", slug="rtx-5070", base_url="https://example.com")
    assert alerts.subscribe(target=500, **kwargs)[0]
    record = alerts._load_all()[0]
    assert alerts.confirm(record["token"])
    old_token = record["token"]
    ok, message = alerts.subscribe(target=450, **kwargs)
    assert ok
    assert "recently" in message
    updated = alerts._load_all()[0]
    assert updated["target"] == 500
    assert updated["confirmed"] is True
    assert updated["token"] == old_token
    assert len(sent) == 1


def test_alert_confirmation_send_does_not_hold_lock(tmp_path, monkeypatch):
    import threading
    _configure(tmp_path, monkeypatch)
    captured = {}

    def check_lock():
        result = []
        def grab():
            acquired = alerts._LOCK.acquire(blocking=False)
            result.append(acquired)
            if acquired:
                alerts._LOCK.release()
        t = threading.Thread(target=grab)
        t.start()
        t.join(timeout=1)
        return result

    def fake_confirm(record, base_url):
        captured["lock_result"] = check_lock()
        return True, ""

    monkeypatch.setattr(alerts, "_send_confirmation", fake_confirm)
    assert alerts.subscribe(
        "a@example.com", "gpu", "RTX 5070", 500, "us", "rtx-5070",
        "https://example.com",
    )[0]
    assert captured["lock_result"] == [True]


def test_alert_confirmed_update_rolls_back_on_send_failure(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(alerts, "CONFIRMATION_COOLDOWN", 0)
    monkeypatch.setattr(alerts, "EMAIL_CONFIRMATION_COOLDOWN", 0)
    monkeypatch.setattr(alerts, "_send_confirmation", lambda record, base_url: (True, ""))
    kwargs = dict(email="a@example.com", cat="gpu", name="RTX 5070",
                  region="us", slug="rtx-5070", base_url="https://example.com")
    assert alerts.subscribe(target=500, **kwargs)[0]
    record = alerts._load_all()[0]
    assert alerts.confirm(record["token"])
    old_token = record["token"]
    monkeypatch.setattr(alerts, "_send_confirmation", lambda record, base_url: (False, "down"))
    ok, message = alerts.subscribe(target=900, **kwargs)
    assert not ok and "down" in message
    updated = alerts._load_all()[0]
    assert updated["target"] == 500
    assert updated["confirmed"] is True
    assert updated["token"] == old_token


def test_confirm_reports_storage_outage(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(alerts.upstash, "configured", lambda: True)

    def broken_get(key):
        raise RuntimeError("upstash unavailable")

    monkeypatch.setattr(alerts.upstash, "get", broken_get)
    assert alerts.confirm("token") is alerts.STORAGE_ERROR
    assert alerts.unsubscribe("token") is None


def test_confirmation_emails_are_throttled_per_address(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(
        alerts, "_send",
        lambda *args, **kwargs: (sent.append(args), (True, ""))[1],
    )

    def subscribe(name):
        return alerts.subscribe(
            "a@example.com", "gpu", name, 500, "us", name.lower(),
            "https://example.com",
        )[0]

    assert subscribe("RTX 5070")
    assert subscribe("RTX 5080")
    assert len(sent) == 1

    records = alerts._load_all()
    # The throttled second request must not create an orphan record.
    assert len(records) == 1
    assert all(not record["confirmed"] for record in records)


def test_confirmation_email_daily_cap_per_address(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(alerts, "EMAIL_CONFIRMATION_COOLDOWN", 0)
    monkeypatch.setattr(alerts, "EMAIL_CONFIRMATIONS_PER_DAY", 2)
    sent = []
    monkeypatch.setattr(
        alerts, "_send",
        lambda *args, **kwargs: (sent.append(args), (True, ""))[1],
    )

    assert alerts.subscribe(
        "a@example.com", "gpu", "RTX 5070", 500, "us", "rtx-5070",
        "https://example.com",
    )[0]
    assert alerts.subscribe(
        "a@example.com", "gpu", "RTX 5080", 600, "us", "rtx-5080",
        "https://example.com",
    )[0]
    assert alerts.subscribe(
        "a@example.com", "gpu", "RTX 5090", 700, "us", "rtx-5090",
        "https://example.com",
    )[0]
    assert len(sent) == 2


def test_subscribe_caps_alerts_per_email(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(alerts, "MAX_PER_EMAIL", 1)
    monkeypatch.setattr(alerts, "_send", lambda *args, **kwargs: (True, ""))
    assert alerts.subscribe(
        "a@example.com", "gpu", "RTX 5070", 500, "us", "rtx-5070", "https://example.com"
    )[0]
    ok, message = alerts.subscribe(
        "a@example.com", "gpu", "RTX 5080", 600, "us", "rtx-5080", "https://example.com"
    )
    assert not ok
    assert "too many" in message


def test_email_provider_network_error_is_reported(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)

    def broken_post(*args, **kwargs):
        raise alerts.requests.RequestException("network down")

    monkeypatch.setattr(alerts.requests, "post", broken_post)
    ok, message = alerts._send(
        "user@example.com", "Subject", "<p>Body</p>", "Body", "token",
        "https://example.com",
    )
    assert not ok
    assert "network" in message or "request" in message


def test_confirmation_body_escapes_html(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    captured = {}
    def fake_send(email, subject, html_body, text_body, token, base_url=None):
        captured["html"] = html_body
        return True, ""
    monkeypatch.setattr(alerts, "_send", fake_send)
    record = {
        "email": "a@example.com", "name": "<script>alert(1)</script>",
        "target": 100, "token": "t", "cat": "cpu", "slug": "x",
    }
    assert alerts._send_confirmation(record, "https://example.com")[0]
    assert "&lt;script&gt;" in captured["html"]
    assert "<script>alert(1)</script>" not in captured["html"]


def test_alert_email_links_to_the_subscribers_region(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    captured = {}

    def fake_send(email, subject, html_body, text_body, token, base_url=None):
        captured["html"] = html_body
        return True, ""

    monkeypatch.setattr(alerts, "_send", fake_send)
    record = {
        "email": "a@example.com", "name": "NVIDIA RTX 5070", "target": 500,
        "token": "t", "cat": "gpu", "slug": "nvidia-rtx-5070", "region": "uk",
    }
    assert alerts._send_alert(record, 450, "https://example.com")[0]
    assert "https://example.com/uk/part/gpu/nvidia-rtx-5070" in captured["html"]


def test_alert_email_headers_strip_newlines(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    captured = {}

    def fake_send(email, subject, html_body, text_body, token, base_url=None):
        captured["subject"] = subject
        return True, ""

    monkeypatch.setattr(alerts, "_send", fake_send)
    record = {
        "email": "a@example.com", "name": "Part\r\nBcc: attacker@example.com",
        "target": 100, "token": "t", "cat": "cpu", "slug": "x",
    }
    assert alerts._send_confirmation(record, "https://example.com")[0]
    assert "\n" not in captured["subject"]
    assert "\r" not in captured["subject"]


def test_bounce_suppression_blocks_resubscribe(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    alerts._save_all([
        {"email": "user@example.com", "cat": "cpu", "name": "CPU A", "target": 200,
         "confirmed": True, "token": "a", "slug": "cpu-a", "region": "us"},
    ])
    assert alerts.suppress("User@Example.com", reason="email.bounced") == 1
    assert alerts._load_all() == []
    assert alerts.is_suppressed("user@example.com")
    ok, message = alerts.subscribe(
        "user@example.com", "cpu", "CPU A", 200, "us", "cpu-a",
        "https://example.com",
    )
    assert not ok and "cannot receive" in message


def test_corrupt_suppression_store_blocks_write(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(alerts.upstash, "configured", lambda: True)

    def get(key):
        if key == alerts.STORE_KEY:
            return None
        return "not-json"

    monkeypatch.setattr(alerts.upstash, "get", get)
    writes = []
    monkeypatch.setattr(
        alerts.upstash, "set_json",
        lambda key, value: writes.append(key),
    )
    assert alerts.suppress("audit@example.com") is None
    assert writes == []
    assert alerts.is_suppressed("audit@example.com") is True


def test_weekly_digest_sends_one_email_per_address(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(
        alerts, "_send",
        lambda *args, **kwargs: (sent.append(args), (True, ""))[1],
    )
    now = 1_000_000
    alerts._save_all([
        {"email": "user@example.com", "cat": "cpu", "name": "CPU A", "target": 200,
         "confirmed": True, "token": "a", "slug": "cpu-a", "region": "us"},
        {"email": "user@example.com", "cat": "gpu", "name": "GPU B", "target": 300,
         "confirmed": True, "token": "b", "slug": "gpu-b", "region": "us"},
    ])
    result = alerts.digest(lambda cat, name, region: 100, "https://example.com", now=now)
    assert result["sent"] == 1
    assert len(sent) == 1
    assert all(record.get("last_digest") for record in alerts._load_all())
    again = alerts.digest(lambda cat, name, region: 100, "https://example.com", now=now + 60)
    assert again["sent"] == 0
    assert len(sent) == 1


def test_run_and_digest_skip_suppressed_addresses(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(alerts, "_send_alert", lambda record, price, base: (sent.append("alert"), (True, ""))[1])
    monkeypatch.setattr(alerts, "_send_digest", lambda email, hits, base: (sent.append("digest"), (True, ""))[1])
    alerts._save_suppressed([{"email": "blocked@example.com", "reason": "bounce", "at": 1}])
    alerts._save_all([
        {"token": "a", "email": "blocked@example.com", "cat": "cpu", "name": "A",
         "slug": "a", "target": 100, "region": "us", "confirmed": True,
         "last_sent": None},
    ])
    result = alerts.run(lambda cat, name, region: 50, "https://example.com")
    assert result["sent"] == 0
    assert sent == []
    result = alerts.digest(lambda cat, name, region: 50, "https://example.com", now=1_000_000)
    assert result["sent"] == 0
    assert sent == []


def test_run_and_digest_fail_closed_when_suppression_store_unreadable(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(alerts, "_load_suppressed", lambda: None)
    alerts._save_all([
        {"token": "a", "email": "a@example.com", "cat": "cpu", "name": "A",
         "slug": "a", "target": 100, "region": "us", "confirmed": True,
         "last_sent": None},
    ])
    assert "error" in alerts.run(lambda cat, name, region: 50, "https://example.com")
    assert "error" in alerts.digest(lambda cat, name, region: 50, "https://example.com", now=1_000_000)


def test_run_sends_once_per_day_and_skips_above_target(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    alerts._save_all([
        {"token": "a", "email": "a@example.com", "cat": "cpu", "name": "A",
         "slug": "a", "target": 100, "region": "us", "confirmed": True,
         "last_sent": None},
        {"token": "b", "email": "b@example.com", "cat": "cpu", "name": "B",
         "slug": "b", "target": 100, "region": "us", "confirmed": True,
         "last_sent": None},
        {"token": "c", "email": "c@example.com", "cat": "cpu", "name": "C",
         "slug": "c", "target": 100, "region": "us", "confirmed": False},
    ])
    monkeypatch.setattr(alerts, "_send_alert", lambda record, price, base: (True, ""))
    prices = {"A": 90, "B": 150}
    result = alerts.run(lambda cat, name, region: prices.get(name), "https://example.com")
    assert result["checked"] == 2
    assert result["sent"] == 1
    assert result["failed"] == 0
    again = alerts.run(lambda cat, name, region: prices.get(name), "https://example.com")
    assert again["sent"] == 0


def test_failed_storage_read_does_not_overwrite_alerts(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(alerts.upstash, "configured", lambda: True)

    def broken_get(key):
        raise RuntimeError("upstash unavailable")

    saved = []
    monkeypatch.setattr(alerts.upstash, "get", broken_get)
    monkeypatch.setattr(alerts, "_save_all", lambda records: saved.append(records))
    ok, message = alerts.subscribe(
        "user@example.com", "gpu", "Intel Arc B580", 200, "us",
        "intel-arc-b580", "https://example.test",
    )
    assert not ok
    assert "storage" in message
    assert saved == []


def test_upstash_storage_roundtrip(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    store = {}
    monkeypatch.setattr(alerts.upstash, "configured", lambda: True)
    monkeypatch.setattr(alerts.upstash, "set",
                        lambda key, value: store.__setitem__(key, value) or "OK")
    monkeypatch.setattr(alerts.upstash, "get", lambda key: store.get(key))
    records = [{
        "token": "t", "email": "a@example.com", "cat": "cpu", "name": "CPU",
        "slug": "cpu", "target": 100, "region": "us", "confirmed": False,
        "created_at": 1, "last_sent": None, "confirmation_sent_at": 0,
    }]
    alerts._save_all(records)
    loaded = alerts._load_all()
    assert len(loaded) == 1
    assert loaded[0]["email"] == "a@example.com"
    assert loaded[0]["token"] == "t"
    assert loaded[0]["target"] == 100.0
    assert alerts.storage_label() == "upstash"
