import copy
import json
import threading
import time
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest
import requests
import urllib3

import accounts
import alerts
import analytics
import app as app_module
import cache
import deal_reports
import deal_store
import deal_verify
import images
import newsletter
import pinned_http
import push
from app import app
from scripts import check_deploy, refresh_data


def _subscription(endpoint="https://fcm.googleapis.com/fcm/send/test"):
    return {
        "endpoint": endpoint,
        "keys": {"p256dh": "p" * 20, "auth": "a" * 20},
    }


# #95: shipping thresholds are not product prices.
def test_price_parser_skips_free_shipping_thresholds():
    from deal_text import parse_price

    assert parse_price("USB-C Cable Free Shipping on $35+") is None
    assert parse_price("USB-C Cable Free Shipping on orders over $35") is None
    assert parse_price("Keyboard $29.99 Free Shipping on orders over $49") == 29.99


# #78: total scrape failure must not look fresh or append history.
def test_total_scrape_failure_preserves_timestamp_and_fails_cli(
        tmp_path, monkeypatch):
    import scrapers.passmark as passmark
    import scrapers.pcpp as pcpp
    import scrapers.prebuilt as prebuilt

    cache_path = tmp_path / "cache_us.json"
    history_path = tmp_path / "price_history_us.json"
    old = {
        "cpus": [{"name": "Test CPU", "price": 100, "mark": 1000}],
        "gpus": [{"name": "Test GPU", "price": 200, "score": 1000}],
        "_saved_at": 123.0,
        "_saved_at_iso": "2026-01-01T00:00:00",
    }
    cache_path.write_text(json.dumps(old), encoding="utf-8")
    monkeypatch.setattr(cache, "_cache_path", lambda region="us": str(cache_path))
    monkeypatch.setattr(cache, "_history_path", lambda region="us": str(history_path))
    monkeypatch.setattr(cache, "_mem_cache", {})
    monkeypatch.setattr(cache, "_meta_cache", {})
    monkeypatch.setattr(cache, "_fx_rate", lambda region: 1.0)
    history_writes = []
    monkeypatch.setattr(
        cache, "_save_history",
        lambda history, region="us": history_writes.append(history),
    )
    for module, name in (
        (passmark, "scrape_cpus"), (passmark, "scrape_gpus"),
        (pcpp, "scrape_parts"), (pcpp, "scrape_cpu_cores"),
        (pcpp, "scrape_gpu_specs"), (prebuilt, "scrape_prebuilts"),
    ):
        monkeypatch.setattr(
            module, name,
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")),
        )

    assert refresh_data.main(["--region", "us"]) == 1
    saved = json.loads(cache_path.read_text(encoding="utf-8"))
    assert saved["_saved_at"] == 123.0
    assert saved["_saved_at_iso"] == "2026-01-01T00:00:00"
    assert saved["_stale"] is True
    assert history_writes == []


# #79: concurrent Upstash mutations must not lose records.
def test_newsletter_concurrent_subscribes_keep_both_records(monkeypatch):
    store = {}
    store_lock = threading.Lock()
    barrier = threading.Barrier(2)
    arrivals = {"count": 0}

    def get_json_strict(key):
        if key != newsletter.STORE_KEY:
            return []
        with store_lock:
            first = arrivals["count"] < 2
            if first:
                arrivals["count"] += 1
        if first:
            barrier.wait(timeout=5)
        acquired = newsletter._LOCK.acquire(blocking=False)
        assert acquired
        if acquired:
            newsletter._LOCK.release()
        with store_lock:
            raw = store.get(key)
        return json.loads(raw) if raw else []

    def set_json(key, value):
        if key != newsletter.STORE_KEY:
            return
        acquired = newsletter._LOCK.acquire(blocking=False)
        assert acquired
        if acquired:
            newsletter._LOCK.release()
        with store_lock:
            store[key] = json.dumps(value)

    monkeypatch.setattr(newsletter.upstash, "configured", lambda: True)
    monkeypatch.setattr(newsletter.upstash, "get_json_strict", get_json_strict)
    monkeypatch.setattr(newsletter.upstash, "set_json", set_json)
    monkeypatch.setattr(newsletter, "_send_email", lambda *a, **k: True)

    results, errors = [], []

    def worker(email):
        try:
            results.append(newsletter.subscribe(email, "https://example.com"))
        except Exception as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(f"u{i}@example.com",))
        for i in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert errors == []
    assert results == [True, True]
    records = json.loads(store[newsletter.STORE_KEY])
    assert {record["email"] for record in records} == {
        "u0@example.com", "u1@example.com",
    }


def test_alerts_concurrent_subscribes_keep_both_records(monkeypatch):
    store = {}
    store_lock = threading.Lock()
    barrier = threading.Barrier(2)
    arrivals = {"count": 0}

    def get(key):
        if key != alerts.STORE_KEY:
            return None
        with store_lock:
            first = arrivals["count"] < 2
            if first:
                arrivals["count"] += 1
        if first:
            barrier.wait(timeout=5)
        acquired = alerts._LOCK.acquire(blocking=False)
        assert acquired
        if acquired:
            alerts._LOCK.release()
        with store_lock:
            return store.get(key)

    def put(key, value):
        if key != alerts.STORE_KEY:
            return
        acquired = alerts._LOCK.acquire(blocking=False)
        assert acquired
        if acquired:
            alerts._LOCK.release()
        with store_lock:
            store[key] = value

    monkeypatch.setattr(alerts.upstash, "configured", lambda: True)
    monkeypatch.setattr(alerts.upstash, "get", get)
    monkeypatch.setattr(alerts.upstash, "set", put)
    monkeypatch.setattr(alerts.upstash, "get_json_strict", lambda key: [])
    monkeypatch.setattr(alerts.upstash, "set_json", lambda key, value: None)
    monkeypatch.setattr(
        alerts, "_send_confirmation", lambda record, base: (True, "")
    )

    results, errors = [], []

    def worker(index):
        try:
            results.append(alerts.subscribe(
                f"u{index}@example.com", "gpu", f"RTX 507{index}", 500,
                "us", f"rtx-507{index}", "https://example.com",
            ))
        except Exception as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(index,)) for index in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert errors == []
    assert all(result[0] for result in results)
    records = json.loads(store[alerts.STORE_KEY])
    assert {record["email"] for record in records} == {
        "u0@example.com", "u1@example.com",
    }


def test_accounts_concurrent_magic_requests_keep_both_accounts(monkeypatch):
    store = {}
    store_lock = threading.Lock()
    barrier = threading.Barrier(2)
    arrivals = {"count": 0}

    def get_json_strict(key):
        if key != accounts.STORE_KEY:
            return []
        with store_lock:
            first = arrivals["count"] < 2
            if first:
                arrivals["count"] += 1
        if first:
            barrier.wait(timeout=5)
        acquired = accounts._LOCK.acquire(blocking=False)
        assert acquired
        if acquired:
            accounts._LOCK.release()
        with store_lock:
            raw = store.get(key)
        return json.loads(raw) if raw else []

    def set_json(key, value):
        if key != accounts.STORE_KEY:
            return
        acquired = accounts._LOCK.acquire(blocking=False)
        assert acquired
        if acquired:
            accounts._LOCK.release()
        with store_lock:
            store[key] = json.dumps(value)

    monkeypatch.setattr(accounts.upstash, "configured", lambda: True)
    monkeypatch.setattr(accounts.upstash, "get_json_strict", get_json_strict)
    monkeypatch.setattr(accounts.upstash, "set_json", set_json)
    monkeypatch.setattr(accounts.mailer, "enabled", lambda: True)
    monkeypatch.setattr(accounts.mailer, "send", lambda *a, **k: True)

    results, errors = [], []

    def worker(index):
        try:
            results.append(accounts.request_magic(
                f"u{index}@example.com", "https://example.com"
            ))
        except Exception as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(index,)) for index in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert errors == []
    assert results == [True, True]
    records = json.loads(store[accounts.STORE_KEY])
    assert {record["email"] for record in records} == {
        "u0@example.com", "u1@example.com",
    }


# #80: module locks must not be held across Upstash network calls.
def test_deal_reports_does_not_hold_lock_during_upstash_calls(monkeypatch):
    monkeypatch.setattr(deal_reports.upstash, "configured", lambda: True)
    store = {
        deal_reports.HIDDEN_KEY: [],
        deal_reports.FILTER_KEY: [],
        deal_reports.STORE_KEY: [],
    }
    checks = []

    def check():
        acquired = deal_reports._LOCK.acquire(blocking=False)
        checks.append(acquired)
        if acquired:
            deal_reports._LOCK.release()

    def get_json_strict(key):
        check()
        return store.get(key)

    def set_json(key, value):
        check()
        store[key] = value

    monkeypatch.setattr(deal_reports.upstash, "get_json_strict", get_json_strict)
    monkeypatch.setattr(deal_reports.upstash, "set_json", set_json)
    deal_reports._HIDDEN_CACHE.update(at=0.0, links=set())
    deal_reports._FILTER_CACHE.update(at=0.0, words=[])
    assert deal_reports.hidden_links() == set()
    assert deal_reports.custom_filters() == []
    assert deal_reports.hide_link("https://example.com/x") is True
    assert deal_reports.add_filter("power bank") is True
    assert deal_reports.add(
        {"link": "https://example.com/x", "reason": "expired"}, now=1000
    ) == "added"
    assert checks and all(checks)


def test_deal_verify_does_not_hold_lock_during_upstash_calls(monkeypatch):
    monkeypatch.setattr(deal_verify, "upstash_configured", lambda: True)
    store = {}
    checks = []

    def check():
        acquired = deal_verify._LOCK.acquire(blocking=False)
        checks.append(acquired)
        if acquired:
            deal_verify._LOCK.release()

    def get_json_strict(key):
        check()
        return store.get(key)

    def set_json(key, value):
        check()
        store[key] = value

    monkeypatch.setattr(deal_verify, "upstash_get_json_strict", get_json_strict)
    monkeypatch.setattr(deal_verify, "upstash_set_json", set_json)
    deal_verify._CACHE.update(at=0.0, checks={})
    assert deal_verify.load_checks() == {}
    monkeypatch.setattr(deal_verify, "fetch_price", lambda url: ("ok", 99.0))
    result = deal_verify.check_deals(
        [{"link": "https://www.newegg.com/p/1", "source": "Newegg", "price": 100}],
        limit=1, now=1000,
    )
    assert result["checked"] == 1
    assert checks and all(checks)


def test_push_does_not_hold_lock_during_upstash_calls(monkeypatch):
    monkeypatch.setattr(push.upstash, "configured", lambda: True)
    store = {}
    checks = []

    def check():
        acquired = push._LOCK.acquire(blocking=False)
        checks.append(acquired)
        if acquired:
            push._LOCK.release()

    def get_json_strict(key):
        check()
        raw = store.get(key)
        return json.loads(raw) if raw else None

    def set_json(key, value):
        check()
        store[key] = json.dumps(value)

    monkeypatch.setattr(push.upstash, "get_json_strict", get_json_strict)
    monkeypatch.setattr(push.upstash, "set_json", set_json)
    monkeypatch.setattr(push, "_resolve_host", lambda host: ["142.250.1.1"])
    assert push.subscribe(_subscription()) is True
    assert push.unsubscribe(_subscription()["endpoint"]) is True
    assert checks and all(checks)


def test_push_send_does_not_hold_lock_during_upstash_calls(monkeypatch):
    monkeypatch.setattr(push.upstash, "configured", lambda: True)
    store = {push.STORE_KEY: json.dumps([{
        "endpoint": "https://fcm.googleapis.com/fcm/send/test",
        "keys": {"p256dh": "p" * 20, "auth": "a" * 20},
        "updated_at": 1,
    }])}
    checks = []

    def check():
        acquired = push._LOCK.acquire(blocking=False)
        checks.append(acquired)
        if acquired:
            push._LOCK.release()

    def get_json_strict(key):
        check()
        raw = store.get(key)
        return json.loads(raw) if raw else None

    def set_json(key, value):
        check()
        store[key] = json.dumps(value)

    class FakeWebPushException(Exception):
        pass

    fake = types.SimpleNamespace(
        WebPushException=FakeWebPushException,
        webpush=lambda **kwargs: None,
    )
    monkeypatch.setitem(__import__("sys").modules, "pywebpush", fake)
    monkeypatch.setattr(push, "enabled", lambda: True)
    monkeypatch.setattr(push, "_resolve_host", lambda host: ["142.250.1.1"])
    monkeypatch.setattr(push.upstash, "get_json_strict", get_json_strict)
    monkeypatch.setattr(push.upstash, "set_json", set_json)
    result = push.send([{"title": "Deal", "price": 1}], "https://example.com")
    assert result["ok"] is True and result["sent"] == 1
    assert checks and all(checks)


def test_analytics_does_not_hold_lock_during_upstash_calls(monkeypatch):
    monkeypatch.setattr(analytics.upstash, "configured", lambda: True)
    store = {}
    checks = []

    def check():
        acquired = analytics._LOCK.acquire(blocking=False)
        checks.append(acquired)
        if acquired:
            analytics._LOCK.release()

    def get_json_strict(key):
        check()
        raw = store.get(key)
        return json.loads(raw) if raw else None

    def set_json(key, value):
        check()
        store[key] = json.dumps(value)

    monkeypatch.setattr(analytics.upstash, "get_json_strict", get_json_strict)
    monkeypatch.setattr(analytics.upstash, "set_json", set_json)
    analytics.track("outbound", "www.amazon.com", now=1000)
    assert analytics.summary(days=1, now=1000)["events"]["outbound"]["www.amazon.com"] == 1
    assert checks and all(checks)


def test_ensure_deals_loaded_does_not_hold_deals_lock_during_remote_load(
        monkeypatch):
    checks = []
    snapshot = {
        "_saved_at": 123.0,
        "deals": [{
            "title": "Persisted GPU", "link": "https://example.com/gpu",
            "price": 499.99,
        }],
        "sources": {},
    }

    def fake_load():
        acquired = app_module._deals_lock.acquire(blocking=False)
        checks.append(acquired)
        if acquired:
            app_module._deals_lock.release()
        return snapshot, False

    monkeypatch.setattr(app_module.deal_store, "load_with_status", fake_load)
    monkeypatch.setattr(app_module, "_deals_cache", {
        "at": 0, "data": [], "loading": False, "sources": {}, "loaded": False,
    })
    monkeypatch.setattr(app_module, "_deals_load_event", None)
    app_module._ensure_deals_loaded()
    assert checks == [True]
    assert app_module._deals_cache["data"][0]["title"] == "Persisted GPU"


# #81: price history memory cache is bounded.
def test_price_history_memory_cache_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "_history_mem", {})
    paths = {}
    regions = ("us", "uk", "ca", "de", "fr", "it", "es")
    for region in regions:
        path = tmp_path / f"price_history_{region}.json"
        path.write_text(json.dumps([
            {"date": "2026-12-01", "ts": 1, "prices": {"cpus": {"CPU": 100}}}
        ]), encoding="utf-8")
        paths[region] = str(path)
    monkeypatch.setattr(cache, "_history_path", lambda region="us": paths[region])
    for region in regions:
        assert cache._load_history(region)
    assert len(cache._history_mem) <= cache.HISTORY_MEM_MAX_REGIONS
    assert "es" in cache._history_mem
    assert "us" not in cache._history_mem
    cache._load_history("us")
    assert "us" in cache._history_mem
    assert len(cache._history_mem) <= cache.HISTORY_MEM_MAX_REGIONS


# #82: deal-health resolver rejects multicast/reserved addresses.
def test_deal_health_rejects_multicast_and_reserved_addresses(monkeypatch):
    import socket

    def fake_getaddrinfo(host, port, *args, **kwargs):
        address = host
        if ":" in address:
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, port, 0, 0))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr(deal_health_socket(), "getaddrinfo", fake_getaddrinfo)
    for address in (
        "224.0.0.1", "239.255.255.250", "ff02::1", "0.0.0.0",
        "fe80::1", "::ffff:127.0.0.1", "10.0.0.1",
    ):
        with pytest.raises(deal_health_module()._UnsafeTarget):
            deal_health_module()._resolve_public_ips(address)
    assert deal_health_module()._resolve_public_ips("142.250.1.1") == ["142.250.1.1"]


def deal_health_module():
    import deal_health
    return deal_health


def deal_health_socket():
    return deal_health_module().socket


# #83: non-ASCII newsletter tokens return 404, never 500.
def test_newsletter_non_ascii_tokens_do_not_crash(tmp_path, monkeypatch):
    monkeypatch.setattr(newsletter, "STORE_FILE", str(tmp_path / "newsletter.json"))
    monkeypatch.setattr(newsletter.upstash, "configured", lambda: False)
    assert newsletter._save([{
        "email": "a@example.com", "token": "abc123", "confirmed": True,
    }])
    assert newsletter.lookup("é") is None
    assert newsletter.confirm("é") is None
    assert newsletter.unsubscribe("é") is False
    client = app.test_client()
    assert client.get("/newsletter/confirm?token=%C3%A9").status_code == 404
    assert client.post("/newsletter/confirm", data={"token": "é"}).status_code == 404
    assert client.get("/newsletter/unsubscribe?token=%C3%A9").status_code == 404
    assert client.post("/newsletter/unsubscribe", data={"token": "é"}).status_code == 404


# #84: account state sanitizer tolerates non-list and non-finite values.
def test_account_state_sanitizer_handles_bad_shapes_and_non_finite_numbers():
    state = accounts._sanitise_state({"watchlist": 5, "saved_builds": 7})
    assert state["watchlist"] == []
    assert state["saved_builds"] == []
    state = accounts._sanitise_state({
        "watchlist": [{"cat": "cpu", "name": "CPU", "threshold": "nan"}],
        "saved_builds": [{"name": "Build", "total": "inf"}],
    })
    assert state["watchlist"][0]["threshold"] is None
    assert state["saved_builds"][0]["total"] == 0.0


# #85: logout reports persistence failure and the route logs it.
def test_account_logout_reports_failed_save(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(accounts, "STORE_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.setattr(accounts.upstash, "configured", lambda: False)
    assert accounts._save([{
        "id": "a1", "email": "a@example.com", "created_at": 1,
        "state": accounts._empty_state(),
        "sessions": [{
            "hash": accounts._hash("session-token"),
            "expires": accounts._now() + 3600,
        }],
    }])
    monkeypatch.setattr(accounts, "_save", lambda records: False)
    assert accounts.logout("session-token") is False

    monkeypatch.setattr(accounts, "logout", lambda token: False)
    client = app.test_client()
    client.set_cookie(accounts.SESSION_COOKIE, "session-token")
    with caplog.at_level("WARNING"):
        response = client.post("/account/logout")
    assert response.status_code == 303
    assert "account logout revocation did not persist" in caplog.text


# #86: service worker never caches account/token pages or no-store responses.
def test_service_worker_bypasses_account_subpaths_and_no_store():
    sw = Path("static/sw.js").read_text(encoding="utf-8")
    assert 'url.pathname.startsWith("/account/")' in sw
    assert "no-store" in sw
    assert "cacheable(res)" in sw


# #87: local scripts default to the live public origin, not Render.
def test_scripts_do_not_default_to_render_origin():
    site_health = Path("scripts/site_health.py").read_text(encoding="utf-8")
    gather_images = Path("scripts/gather_images.py").read_text(encoding="utf-8")
    assert "onrender.com" not in site_health
    assert "onrender.com" not in gather_images
    assert "pc-parts-an-deals.foo" in site_health
    assert "pc-parts-an-deals.foo" in gather_images


# #88: malformed verified_images.json shape does not break part pages.
def test_malformed_verified_images_shape_does_not_crash(tmp_path, monkeypatch):
    path = tmp_path / "verified_images.json"
    path.write_text(json.dumps({"images": []}), encoding="utf-8")
    monkeypatch.setattr(images, "VERIFIED_PATH", str(path))
    monkeypatch.setattr(images, "_verified", None)
    monkeypatch.setattr(images, "_verified_mtime", 0)
    assert images._load_verified() == {}
    response = app.test_client().get("/part/gpu/intel-arc-b580")
    assert response.status_code == 200


# #89: malformed external feed records are skipped, not fatal.
def test_malformed_newegg_records_are_skipped():
    payload = {"TodayItems": [
        {"ItemBase": "not-a-dict"},
        {"ItemBase": {
            "Item": "17-139-336",
            "Description": {"Title": "CORSAIR RMe Series RM850e 850 W Power Supply"},
            "FinalPrice": 94.99,
            "Instock": True,
        }},
    ]}
    deals, seen = [], {}
    app_module._parse_newegg_deals(payload, deals, seen, now="2026-12-01T00:00:00+00:00")
    assert len(deals) == 1
    assert deals[0]["price"] == 94.99


def test_malformed_reddit_records_are_skipped(monkeypatch):
    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": {"children": [
                {"data": {
                    "title": "[MOBO] ASUS B650E-F Gaming WiFi $199.99",
                    "url": "https://example.com/mobo",
                    "created_utc": "not-a-number",
                    "selftext": "",
                }},
                {"data": "not-a-dict"},
                {"data": {
                    "title": 123,
                    "url": "https://example.com/bad",
                }},
            ]}}

    monkeypatch.delenv("REDDIT_CLIENT_ID", raising=False)
    monkeypatch.delenv("REDDIT_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResponse())
    deals, seen = [], {}
    count, error, note = app_module._fetch_reddit_deals(deals, seen)
    assert error is None
    assert count == 1
    assert deals[0]["cat"] == "motherboard"
    assert deals[0]["pubDate"] == ""


# #90: retailer price verification bounds response bodies.
def test_price_verification_rejects_oversized_response(monkeypatch):
    class FakeHTTPResponse:
        status = 200
        headers = urllib3.HTTPHeaderDict({"Content-Type": "text/html; charset=utf-8"})

        def __init__(self, total):
            self.remaining = total
            self.read_calls = 0

        def read(self, amt=None, decode_content=True):
            self.read_calls += 1
            if self.remaining <= 0:
                return b""
            size = self.remaining if amt is None else min(int(amt), self.remaining)
            self.remaining -= size
            return b"x" * size

        def release_conn(self):
            pass

        def close(self):
            pass

    fake = FakeHTTPResponse(10 * 1024 * 1024)
    response = pinned_http.PinnedResponse(fake, None, max_bytes=100)
    with pytest.raises(pinned_http.PinnedFetchError):
        response.read_text()
    assert fake.remaining > 0

    monkeypatch.setattr(
        deal_verify.url_guard, "normalize_http_url",
        lambda url, hosts=None: url,
    )
    monkeypatch.setattr(
        deal_verify, "_open_pinned",
        lambda url: pinned_http.PinnedResponse(
            FakeHTTPResponse(10 * 1024 * 1024), None,
            max_bytes=deal_verify.MAX_RESPONSE_BYTES,
        ),
    )
    assert deal_verify.fetch_price("https://www.newegg.com/p/1") == ("error", None)


# #92: /version reports the commit captured at process start and deploy check
# flags a process that predates HEAD.
def test_version_commit_is_captured_at_process_start(monkeypatch):
    original = app_module.APP_COMMIT
    monkeypatch.setattr(
        app_module, "_git_commit_from_files", lambda repo_dir: "ffffffffffff"
    )
    monkeypatch.setenv("GIT_COMMIT", "eeeeeeeeeeee")
    version = app.test_client().get("/version").get_json()
    assert version["commit"] == original


def test_deploy_check_detects_process_older_than_head():
    commit_time = datetime(2026, 1, 2, tzinfo=timezone.utc).timestamp()
    old = {
        "commit": "abc123def456",  # pragma: allowlist secret
        "started_at": "2026-01-01T00:00:00+00:00",
    }
    assert check_deploy.check_version(old, commit_time, "abc123def4567890")  # pragma: allowlist secret
    fresh = {
        "commit": "abc123def456",  # pragma: allowlist secret
        "started_at": "2026-01-03T00:00:00+00:00",
    }
    assert check_deploy.check_version(fresh, commit_time, "abc123def4567890") == []  # pragma: allowlist secret
    stale_commit = {
        "commit": "111111111111",
        "started_at": "2026-01-03T00:00:00+00:00",
    }
    assert check_deploy.check_version(
        stale_commit, commit_time, "abc123def4567890"  # pragma: allowlist secret
    )


# #94: a transient remote read failure does not disable remote writes or let a
# stale remote snapshot roll back a newer local one.
def test_deal_store_prefers_newer_snapshot_and_recovers_remote(tmp_path, monkeypatch):
    stored = {}
    monkeypatch.setattr(deal_store.upstash, "configured", lambda: True)
    monkeypatch.setattr(
        deal_store.upstash, "set",
        lambda key, value: stored.__setitem__(key, value),
    )
    monkeypatch.setattr(deal_store.upstash, "get", lambda key: stored.get(key))
    path = tmp_path / "deals_us.json.gz"
    local = {"_saved_at": 200.0, "deals": [{"title": "Newer local"}], "sources": {}}
    remote_old = {"_saved_at": 100.0, "deals": [{"title": "Older remote"}], "sources": {}}
    deal_store.save(local, path=path, remote=False)
    stored["pcparts:deals:us"] = deal_store._serialize(remote_old)

    def broken_get(key):
        raise RuntimeError("upstash unavailable")

    monkeypatch.setattr(deal_store.upstash, "get", broken_get)
    loaded, failed = deal_store.load_with_status(path=path, remote=True)
    assert loaded == local and failed is True

    monkeypatch.setattr(deal_store.upstash, "get", lambda key: stored.get(key))
    loaded, failed = deal_store.load_with_status(path=path, remote=True)
    assert loaded == local and failed is False

    remote_new = {"_saved_at": 300.0, "deals": [{"title": "Newer remote"}], "sources": {}}
    stored["pcparts:deals:us"] = deal_store._serialize(remote_new)
    loaded, failed = deal_store.load_with_status(path=path, remote=True)
    assert loaded == remote_new and failed is False


def test_deal_refresh_resumes_remote_save_after_failed_remote_load(monkeypatch):
    monkeypatch.delenv("REDDIT_CLIENT_ID", raising=False)
    monkeypatch.delenv("REDDIT_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(
        app_module.deal_store, "load_with_status", lambda: ({}, True)
    )
    monkeypatch.setattr(app_module, "_deals_cache", {
        "at": 0, "data": [], "loading": False, "sources": {}, "loaded": False,
    })
    monkeypatch.setattr(app_module, "_deals_load_event", None)
    monkeypatch.setattr(
        app_module, "_fetch_newegg_deals",
        lambda deals, seen: (0, "offline", None),
    )

    def microcenter(deals, seen):
        deals.append({
            "title": "AMD Ryzen 7 9800X3D 8-Core Desktop CPU",
            "link": "https://www.microcenter.com/product/1",
            "desc": "", "pubDate": "2026-12-01T00:00:00+00:00",
            "price": 399.99, "cat": "cpu", "merchant": "Micro Center",
            "source": "Micro Center", "image": None, "was_price": None,
            "badge": None,
        })
        return 1, None, None

    monkeypatch.setattr(app_module, "_fetch_microcenter_deals", microcenter)
    monkeypatch.setattr(app_module.retailer_api, "fetch_all", lambda: ([], {}))
    monkeypatch.setattr(
        requests, "get",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    monkeypatch.setattr(
        app_module, "_fetch_rss_deals",
        lambda source, url, deals, seen: (0, "offline"),
    )
    saves = {}
    monkeypatch.setattr(
        app_module.deal_store, "save",
        lambda payload, **kwargs: saves.update(payload=payload, **kwargs),
    )
    app_module._refresh_deals_inner()
    assert saves["payload"]["deals"]
    assert saves["remote"] is True
