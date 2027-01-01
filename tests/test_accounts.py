import re

import accounts
import mailer
from app import app


def _capture_email(monkeypatch, sent):
    monkeypatch.setattr(mailer, "enabled", lambda: True)
    monkeypatch.setattr(
        mailer, "send",
        lambda to, subject, body, text, headers=None: sent.append(
            {"to": to, "subject": subject, "body": body, "text": text}
        ) or True,
    )


def test_magic_link_roundtrip_and_state_sync(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "STORE_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.setattr(accounts.upstash, "configured", lambda: False)
    sent = []
    _capture_email(monkeypatch, sent)

    assert accounts.request_magic("Test@Example.com", "https://example.com")
    assert sent and sent[0]["to"] == "test@example.com"
    token = re.search(r"token=([A-Za-z0-9_-]+)", sent[0]["text"]).group(1)

    record, session = accounts.verify_magic(token)
    assert record and record["email"] == "test@example.com"
    assert session
    assert accounts.verify_magic(token) == (None, None)  # one-time link

    saved = accounts.save_state(session, {
        "region": "uk",
        "region_set": True,
        "watchlist": [
            {"cat": "cpu", "name": "AMD Ryzen 7 9800X3D", "threshold": 300},
            {"cat": "not-a-cat", "name": "bad", "threshold": 1},
        ],
        "saved_builds": [{
            "name": "Gaming build",
            "total": 999.99,
            "selections": {"cpu": "AMD Ryzen 7 9800X3D", "bad": "x"},
        }],
    })
    assert saved["state"]["region"] == "uk"
    assert len(saved["state"]["watchlist"]) == 1
    assert saved["state"]["watchlist"][0]["threshold"] == 300
    assert saved["state"]["saved_builds"][0]["selections"] == {
        "cpu": "AMD Ryzen 7 9800X3D"
    }
    assert accounts.public_state(accounts.lookup_session(session))["email"] == "test@example.com"
    assert accounts.logout(session)
    assert accounts.lookup_session(session) is None


def test_account_store_malformed_remote_fails_closed(monkeypatch):
    monkeypatch.setattr(accounts.upstash, "configured", lambda: True)

    def corrupt(key):
        raise accounts.upstash.StoreReadError("invalid JSON")

    monkeypatch.setattr(accounts.upstash, "get_json_strict", corrupt)
    writes = []
    monkeypatch.setattr(
        accounts.upstash, "set_json", lambda key, value: writes.append(value)
    )
    monkeypatch.setattr(accounts.mailer, "enabled", lambda: True)
    assert accounts._load_strict() is None
    assert accounts.request_magic("x@example.com", "https://example.com") is False
    assert writes == []


def test_account_suppress_marks_address_and_blocks_magic_links(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "STORE_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.setattr(accounts.upstash, "configured", lambda: False)
    monkeypatch.setattr(accounts.mailer, "enabled", lambda: True)
    assert accounts._save([{
        "id": "a1",
        "email": "bounce@example.com",
        "created_at": 1,
        "state": accounts._empty_state(),
        "sessions": [{
            "hash": accounts._hash("session-token"),
            "expires": accounts._now() + 3600,
        }],
        "magic_hash": "old",
    }])
    assert accounts.suppress("Bounce@Example.com") is True
    record = accounts._load_strict()[0]
    assert record["suppressed"] is True
    assert "magic_hash" not in record
    assert record["sessions"] == []
    assert accounts.lookup_session("session-token") is None
    assert accounts.request_magic("bounce@example.com", "https://example.com") is False
    assert accounts.suppress("absent@example.com") is True
    assert accounts.request_magic("absent@example.com", "https://example.com") is False


def test_account_magic_links_are_throttled_per_address(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "STORE_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.setattr(accounts.upstash, "configured", lambda: False)
    monkeypatch.setattr(accounts, "MAGIC_EMAIL_COOLDOWN", 0)
    monkeypatch.setattr(accounts, "MAGIC_EMAILS_PER_DAY", 2)
    sent = []
    _capture_email(monkeypatch, sent)
    assert accounts.request_magic("a@example.com", "https://example.com") is True
    assert accounts.request_magic("a@example.com", "https://example.com") is True
    assert len(sent) == 2
    assert accounts.request_magic("a@example.com", "https://example.com") is False
    assert len(sent) == 2

    sent.clear()
    monkeypatch.setattr(accounts, "MAGIC_EMAIL_COOLDOWN", 300)
    monkeypatch.setattr(accounts, "MAGIC_EMAILS_PER_DAY", 20)
    assert accounts.request_magic("b@example.com", "https://example.com") is True
    assert accounts.request_magic("b@example.com", "https://example.com") is False
    assert len(sent) == 1


def test_failed_magic_link_send_does_not_block_immediate_retry(
        tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "STORE_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.setattr(accounts.upstash, "configured", lambda: False)
    sent = []

    def fake_send(to, subject, body, text, headers=None):
        sent.append(text)
        return len(sent) > 1

    monkeypatch.setattr(mailer, "enabled", lambda: True)
    monkeypatch.setattr(mailer, "send", fake_send)
    assert accounts.request_magic("retry@example.com", "https://example.com") is False
    assert accounts._load_strict() == []
    assert len(sent) == 1
    assert accounts.request_magic("retry@example.com", "https://example.com") is True
    assert len(sent) == 2
    token = re.search(r"token=([A-Za-z0-9_-]+)", sent[-1]).group(1)
    record, session = accounts.verify_magic(token)
    assert record and record["email"] == "retry@example.com" and session


def test_account_request_magic_does_not_hold_lock_during_upstash_calls(
        tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "STORE_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.setattr(accounts.upstash, "configured", lambda: True)
    lock_checks = []

    def check_lock():
        acquired = accounts._LOCK.acquire(blocking=False)
        lock_checks.append(acquired)
        if acquired:
            accounts._LOCK.release()

    def get_json_strict(key):
        if key == accounts.STORE_KEY:
            check_lock()
            return []
        return []

    def set_json(key, value):
        if key == accounts.STORE_KEY:
            check_lock()

    monkeypatch.setattr(accounts.upstash, "get_json_strict", get_json_strict)
    monkeypatch.setattr(accounts.upstash, "set_json", set_json)
    monkeypatch.setattr(mailer, "enabled", lambda: True)
    monkeypatch.setattr(mailer, "send", lambda *a, **k: True)
    assert accounts.request_magic("a@example.com", "https://example.com") is True
    assert lock_checks and all(lock_checks)


def test_account_session_cookie_is_secure_and_httponly(monkeypatch):
    monkeypatch.setenv("SITE_URL", "https://pc-parts-an-deals.foo")
    monkeypatch.setattr(
        accounts, "verify_magic",
        lambda token: ({"email": "cookie@example.com"}, "test-session-token"),
    )
    response = app.test_client().post(
        "/account/verify", data={"token": "one-time"},
        base_url="https://pc-parts-an-deals.foo",
    )
    assert response.status_code == 303
    cookie = response.headers.get("Set-Cookie") or ""
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    assert "SameSite=Lax" in cookie
    assert "Path=/" in cookie


def test_account_routes_require_a_session_and_save_state(tmp_path, monkeypatch):
    monkeypatch.setenv("SITE_URL", "https://example.com")
    monkeypatch.setattr(accounts, "STORE_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.setattr(accounts.upstash, "configured", lambda: False)
    sent = []
    _capture_email(monkeypatch, sent)
    client = app.test_client()

    assert client.get("/account").status_code == 200
    assert client.get("/api/account").status_code == 401
    posted = client.post(
        "/account/login",
        data={"email": "sync@example.com"},
    )
    assert posted.status_code == 200
    assert "Check your inbox" in posted.get_data(as_text=True)
    token = re.search(r"token=([A-Za-z0-9_-]+)", sent[0]["text"]).group(1)
    record, session = accounts.verify_magic(token)
    assert record and session

    client.set_cookie(accounts.SESSION_COOKIE, session)
    current = client.get("/api/account")
    assert current.status_code == 200
    assert current.get_json()["email"] == "sync@example.com"
    updated = client.post(
        "/api/account/state",
        json={"region": "ca", "region_set": True, "watchlist": [], "saved_builds": []},
    )
    assert updated.status_code == 200
    assert updated.get_json()["state"]["region"] == "ca"
    assert client.post("/account/logout").status_code == 303
    assert client.get("/api/account").status_code == 401


def test_login_csrf_foreign_origin_is_rejected(monkeypatch):
    import app as app_module
    app_module._RATE_BUCKETS.clear()
    called = []
    monkeypatch.setattr(
        accounts, "verify_magic", lambda token: called.append(token) or (None, None)
    )
    client = app.test_client()
    response = client.post(
        "/account/verify", data={"token": "attacker-token"},
        headers={"Origin": "https://evil.example"},
    )
    assert response.status_code == 403
    assert called == []
    same_origin = client.post(
        "/account/verify", data={"token": "attacker-token"},
        headers={"Origin": "http://localhost"},
    )
    assert same_origin.status_code != 403
    assert called == ["attacker-token"]


def test_account_login_fails_closed_without_canonical_origin(monkeypatch):
    import app as app_module
    app_module._RATE_BUCKETS.clear()
    monkeypatch.delenv("SITE_URL", raising=False)
    monkeypatch.delenv("ALERT_BASE_URL", raising=False)
    monkeypatch.setattr(app_module.alert_store, "BASE_URL", "")
    sent = []
    monkeypatch.setattr(
        accounts, "request_magic", lambda email, base_url: sent.append((email, base_url)) or True
    )
    client = app.test_client()
    # Foreign Host on an email/session route is rejected when unconfigured.
    bad_host = client.post(
        "/account/login", data={"email": "victim@example.com"},
        base_url="http://evil.example",
    )
    assert bad_host.status_code == 400
    ok = client.post("/account/login", data={"email": "victim@example.com"})
    assert ok.status_code == 200
    assert sent == []
