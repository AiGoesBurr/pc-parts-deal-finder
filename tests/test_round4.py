import base64
import copy
import json
import os
import sys
import threading
import time
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest
import requests

import accounts
import alerts
import app as app_module
import cache
import deal_health
import deal_reports
import deal_verify
import images
import newsletter
import push
from app import app
from deal_text import parse_price
from scripts import check_deploy, refresh_data
from store_sync import optimistic_update


def _clear_rate():
    app_module._RATE_BUCKETS.clear()


# #96: non-ASCII auth/cron/signature tokens return 403/400, never 500.
def test_non_ascii_auth_tokens_do_not_crash(monkeypatch):
    _clear_rate()
    monkeypatch.setenv("CSP_REPORT_TOKEN", "csp-token")
    monkeypatch.setenv("RUM_TOKEN", "rum-token")
    monkeypatch.setenv("DEAL_LINK_TOKEN", "deal-token")
    monkeypatch.setenv("SCRAPE_TOKEN", "scrape-token")
    monkeypatch.setenv("ALERT_CRON_TOKEN", "cron-token")
    monkeypatch.setenv("MODERATION_USER", "moduser")
    monkeypatch.setenv("MODERATION_PASSWORD", "modpass")
    monkeypatch.setenv(
        "RESEND_WEBHOOK_SECRET",
        "whsec_" + base64.b64encode(b"x" * 24).decode("ascii"),
    )
    client = app.test_client()
    assert client.get("/api/csp-summary", headers={"X-CSP-Token": "\xe9"}).status_code == 403
    assert client.get("/api/vitals-summary", headers={"X-RUM-Token": "\xe9"}).status_code == 403
    assert client.get("/api/insights", headers={"X-Insights-Token": "\xe9"}).status_code == 403
    assert client.post("/api/scrape", headers={"X-Scrape-Token": "\xe9"}).status_code == 403
    assert client.get("/api/deal-links/status", headers={"X-Deal-Link-Token": "\xe9"}).status_code == 403
    assert client.post("/api/alerts/run", data={"token": "\xe9"}).status_code == 403
    assert client.post("/api/alerts/digest", data={"token": "\xe9"}).status_code == 403
    assert client.post("/api/newsletter/digest", data={"token": "\xe9"}).status_code == 403
    assert client.post("/api/push/send", data={"token": "\xe9"}).status_code == 403
    assert client.get("/go?u=https%3A%2F%2Fexample.com&sig=%C3%A9").status_code == 400
    auth = base64.b64encode(b"moduser:modpass").decode("ascii")
    assert client.post(
        "/admin/deal-reports",
        headers={"Authorization": "Basic " + auth},
        data={"action": "filter", "word": "x", "csrf_token": "\xe9"},
    ).status_code == 403
    assert client.post(
        "/api/resend-webhook",
        data=b"{}",
        headers={
            "svix-id": "msg_1",
            "svix-timestamp": str(int(time.time())),
            "svix-signature": "v1,\xe9",
            "Content-Type": "application/json",
        },
    ).status_code == 403


# #97: supplied mutation lock is never held while store callbacks run, and a
# second mutation's initial read can proceed while the first commit read sleeps.
def test_optimistic_update_does_not_hold_lock_during_callbacks():
    lock = threading.Lock()
    records = {"value": [{"name": "a"}]}
    checks = []

    def load():
        acquired = lock.acquire(blocking=False)
        checks.append(acquired)
        if acquired:
            lock.release()
        return copy.deepcopy(records["value"])

    def save(updated):
        acquired = lock.acquire(blocking=False)
        checks.append(acquired)
        if acquired:
            lock.release()
        records["value"] = copy.deepcopy(updated)
        return True

    def mutate(items):
        items.append({"name": "b"})
        return "ok", items

    assert optimistic_update(load, save, mutate, lock, None, None) == "ok"
    assert checks and all(checks)
    assert [item["name"] for item in records["value"]] == ["a", "b"]


def test_optimistic_update_second_mutation_progresses_during_slow_commit():
    lock = threading.Lock()
    state = {"reads": 0, "records": [], "errors": []}
    state_lock = threading.Lock()
    commit_started = threading.Event()
    second_loaded = threading.Event()
    release_commit = threading.Event()

    def load():
        if lock.acquire(blocking=False):
            lock.release()
        else:
            state["errors"].append("lock held during load")
        with state_lock:
            state["reads"] += 1
            read_number = state["reads"]
        if read_number == 2:
            commit_started.set()
            release_commit.wait(timeout=5)
        elif read_number == 3:
            second_loaded.set()
        with state_lock:
            return copy.deepcopy(state["records"])

    def save(records):
        if lock.acquire(blocking=False):
            lock.release()
        else:
            state["errors"].append("lock held during save")
        with state_lock:
            state["records"] = copy.deepcopy(records)
        return True

    def make_mutate(name):
        def mutate(items):
            items.append(name)
            return name, items
        return mutate

    results = []

    def run(name):
        try:
            results.append(optimistic_update(
                load, save, make_mutate(name), lock, None, None,
            ))
        except Exception as exc:  # pragma: no cover - asserted below
            state["errors"].append(exc)

    first = threading.Thread(target=run, args=("a",))
    first.start()
    assert commit_started.wait(timeout=5)
    second = threading.Thread(target=run, args=("b",))
    second.start()
    assert second_loaded.wait(timeout=5)
    release_commit.set()
    first.join(timeout=5)
    second.join(timeout=5)
    assert state["errors"] == []
    assert sorted(state["records"]) == ["a", "b"]
    assert sorted(results) == ["a", "b"]


# #98: push.send merge must preserve a subscription committed mid-merge.
def test_push_send_preserves_subscription_committed_between_reads(monkeypatch):
    first = {
        "endpoint": "https://fcm.googleapis.com/fcm/send/a",
        "keys": {"p256dh": "p" * 20, "auth": "a" * 20},
        "updated_at": 1,
    }
    second = {
        "endpoint": "https://fcm.googleapis.com/fcm/send/b",
        "keys": {"p256dh": "p" * 20, "auth": "a" * 20},
        "updated_at": 2,
    }
    store = [dict(first)]
    loads = {"count": 0}

    def load():
        loads["count"] += 1
        snapshot = copy.deepcopy(store)
        if loads["count"] == 2:
            store.append(dict(second))
        return snapshot

    def save(records):
        store[:] = copy.deepcopy(records)
        return True

    class FakeWebPushException(Exception):
        pass

    fake = types.SimpleNamespace(
        WebPushException=FakeWebPushException,
        webpush=lambda **kwargs: None,
    )
    monkeypatch.setitem(sys.modules, "pywebpush", fake)
    monkeypatch.setattr(push, "enabled", lambda: True)
    monkeypatch.setattr(push, "_load_strict", load)
    monkeypatch.setattr(push, "_save", save)
    monkeypatch.setattr(push, "_resolve_host", lambda host: ["142.250.1.1"])
    result = push.send([{"title": "Deal", "price": 1}], "https://example.test")
    assert result["ok"] is True and result["sent"] == 1
    assert {item["endpoint"] for item in store} == {
        first["endpoint"], second["endpoint"],
    }


# #99: malformed deal_health entries are sanitized instead of crashing pages/jobs.
def test_deal_health_malformed_entries_are_ignored(tmp_path, monkeypatch):
    path = tmp_path / "deal_health.json"
    path.write_text(json.dumps({
        "bad": "not-a-dict",
        "example.com/x": {"checked_at": "bad", "errors": "oops", "status": "weird"},
        "example.com/ok": {"status": "alive", "checked_at": 123},
    }), encoding="utf-8")
    entries = deal_health.load(str(path))
    assert set(entries) == {"example.com/x", "example.com/ok"}
    assert entries["example.com/x"]["checked_at"] is None
    assert entries["example.com/x"]["errors"] == 0
    assert entries["example.com/ok"]["checked_at"] == 123.0

    monkeypatch.setattr(deal_health, "_check_one", lambda url, timeout: ("alive", 200))
    new_entries, summary = deal_health.check_deals(
        [{"link": "https://example.com/x"}],
        previous={
            "example.com/x": {"checked_at": "bad", "errors": "bad"},
            "bad": "not-a-dict",
        },
        limit=1, now=1000,
    )
    assert new_entries["example.com/x"]["status"] == "alive"
    assert summary["checked"] == 1

    original_health = copy.deepcopy(app_module._deal_health)
    monkeypatch.setattr(app_module, "DEAL_HEALTH_PATH", str(path))
    monkeypatch.setattr(app_module, "_deal_health", {
        "loaded": False, "entries": {}, "summary": {}, "checked_at": None,
        "running": False, "attempted_at": 0.0, "last_error": None,
    })
    app_module._ensure_deal_health_loaded()
    assert app_module._deal_health["loaded"] is True
    deal = {"title": "x", "link": "https://example.com/x"}
    assert app_module._deal_is_dead(deal) is False
    app_module._annotate_deal_health(deal)
    # Even if the in-memory map is externally corrupted, readers stay safe.
    monkeypatch.setattr(app_module, "_deal_health", {
        "loaded": True, "entries": {"example.com/x": "not-a-dict"},
        "checked_at": None, "attempted_at": 0.0, "last_error": None,
    })
    assert app_module._deal_is_dead(deal) is False
    app_module._annotate_deal_health(deal)


def test_malformed_deal_health_file_routes_do_not_crash(tmp_path, monkeypatch):
    path = tmp_path / "deal_health.json"
    path.write_text(json.dumps({
        "bad": "not-a-dict",
        "example.com/x": {"checked_at": "bad", "errors": "bad", "status": "weird"},
    }), encoding="utf-8")
    monkeypatch.setattr(app_module, "DEAL_HEALTH_PATH", str(path))
    monkeypatch.setattr(app_module, "_deal_health", {
        "loaded": False, "entries": {}, "summary": {}, "checked_at": None,
        "running": False, "attempted_at": 0.0, "last_error": None,
    })
    monkeypatch.setattr(app_module, "fetch_deals", lambda *a, **k: [])
    _clear_rate()
    client = app.test_client()
    assert client.get("/health").status_code in (200, 503)
    assert client.get("/deals").status_code == 200


# #100: malformed cache shapes, row numbers and timestamps are normalized.
def test_cache_clean_normalizes_bad_shapes_and_fields():
    data = {
        "cpus": [{"name": "CPU", "price": "NaN", "mark": "bad", "cores": "4"}],
        "memory": "not-a-list",
        "gpus": None,
        "_saved_at": "2026-12-01T00:00:00",
    }
    cleaned = cache._clean_cache(data)
    assert cleaned["memory"] == []
    assert cleaned["gpus"] == []
    row = cleaned["cpus"][0]
    assert row["price"] is None
    assert row["mark"] is None
    assert row["cores"] == 4.0
    assert cleaned["_saved_at"] is None
    assert cache.is_stale({"cpus": [], "_saved_at": "bad"}) is True

    monkeypatch_get = lambda region="us": cache._clean_cache(copy.deepcopy(data))
    old_get = app_module.get_data
    app_module.get_data = monkeypatch_get
    try:
        client = app.test_client()
        assert client.get("/leaderboard").status_code == 200
        assert client.get("/api/autobuild?budget=1500").status_code == 200
    finally:
        app_module.get_data = old_get


def test_malformed_cache_file_routes_do_not_crash(tmp_path, monkeypatch):
    cache_path = tmp_path / "cache_us.json"
    cache_path.write_text(json.dumps({
        "cpus": "not-a-list",
        "gpus": [{"name": "GPU", "price": "NaN", "value": "inf"}],
        "memory": None,
        "_saved_at": "2026-12-01T00:00:00",
        "_saved_at_iso": 123,
    }), encoding="utf-8")
    monkeypatch.setattr(cache, "_cache_path", lambda region="us": str(cache_path))
    monkeypatch.setattr(cache, "_mem_cache", {})
    monkeypatch.setattr(cache, "_meta_cache", {})
    monkeypatch.setattr(cache, "_cache_locks", {})
    monkeypatch.setattr(app_module, "fetch_deals", lambda *a, **k: [])
    _clear_rate()
    client = app.test_client()
    assert client.get("/").status_code == 200
    assert client.get("/health").status_code in (200, 503)
    assert client.get("/leaderboard").status_code == 200
    assert client.get("/api/autobuild?budget=1500").status_code == 200
    cpu_index, gpu_index, extra = app_module._deal_part_index("us")
    assert isinstance(cpu_index, dict) and isinstance(gpu_index, dict)
    assert isinstance(extra, dict)


# #101: malformed price-history snapshots are skipped safely.
def test_malformed_price_history_is_skipped(tmp_path, monkeypatch):
    path = tmp_path / "price_history_us.json"
    path.write_text(json.dumps([
        "bad",
        {"prices": "oops"},
        {"prices": {"cpus": "oops"}},
        {"prices": {"cpus": {"CPU": "bad"}}},
        {"date": "2026-12-01", "ts": "bad", "prices": {
            "cpus": {"CPU": 100}, "gpus": "bad",
        }},
    ]), encoding="utf-8")
    monkeypatch.setattr(cache, "_history_path", lambda region="us": str(path))
    monkeypatch.setattr(cache, "_history_mem", {})
    assert cache.get_price_history("cpu", "CPU", "us") == [
        {"ts": None, "price": 100.0}
    ]
    assert cache.get_price_history("gpu", "GPU", "us") == []
    stats = app_module._part_history_stats([
        "bad", {"ts": "x", "price": "bad"}, {"ts": 1, "price": 50},
    ])
    assert stats["count"] == 1 and stats["latest"] == 50.0
    _clear_rate()
    client = app.test_client()
    assert client.get("/api/history?cat=cpu&name=CPU").status_code == 200


def test_malformed_price_history_routes_do_not_crash(tmp_path, monkeypatch):
    cache_path = tmp_path / "cache_us.json"
    cache_path.write_text(json.dumps({
        "gpus": [{
            "name": "Intel Arc B580", "price": 249.0, "value": 1.0,
            "mark": 12000, "vram_gb": 12,
        }],
        "_saved_at": time.time(),
        "_saved_at_iso": "2026-12-25T00:00:00",
    }), encoding="utf-8")
    history_path = tmp_path / "price_history_us.json"
    history_path.write_text(json.dumps([
        "bad",
        {"date": "2026-12-01", "ts": 1, "prices": "oops"},
        {"date": "2026-12-02", "ts": 2, "prices": {"gpus": {"Intel Arc B580": 239}}},
    ]), encoding="utf-8")
    monkeypatch.setattr(cache, "_cache_path", lambda region="us": str(cache_path))
    monkeypatch.setattr(cache, "_history_path", lambda region="us": str(history_path))
    monkeypatch.setattr(cache, "_mem_cache", {})
    monkeypatch.setattr(cache, "_meta_cache", {})
    monkeypatch.setattr(cache, "_history_mem", {})
    _clear_rate()
    client = app.test_client()
    slug = app_module.part_slug("Intel Arc B580")
    assert client.get(f"/part/gpu/{slug}").status_code == 200
    assert client.get(f"/price-history/gpu/{slug}").status_code == 200
    history = client.get("/api/history?cat=gpu&name=Intel%20Arc%20B580")
    assert history.status_code == 200
    assert history.get_json()["history"] == [{"ts": 2.0, "price": 239.0}]


# #102: malformed price-check entries are dropped and never crash deals.
def test_malformed_price_check_entries_are_dropped(tmp_path, monkeypatch):
    now = time.time()
    path = tmp_path / "checks.json"
    path.write_text(json.dumps({
        "https://www.newegg.com/p/bad": "not-a-dict",
        "https://www.newegg.com/p/badtime": {"checked_at": "bad"},
        "https://www.newegg.com/p/ok": {"status": "ok", "checked_at": now, "price": 99},
    }), encoding="utf-8")
    monkeypatch.setattr(deal_verify, "STORE_FILE", str(path))
    monkeypatch.setattr(deal_verify, "upstash_configured", lambda: False)
    monkeypatch.setattr(deal_verify, "_CACHE", {"at": 0.0, "checks": {}})
    checks = deal_verify._load()
    assert set(checks) == {"https://www.newegg.com/p/ok"}
    assert deal_verify.check_for("https://www.newegg.com/p/bad") is None
    monkeypatch.setattr(deal_verify, "fetch_price", lambda url: ("ok", 99.0))
    result = deal_verify.check_deals([
        {"link": "https://www.newegg.com/p/new", "source": "Newegg", "price": 100},
    ], limit=1, now=now)
    assert result["checked"] == 1
    assert deal_verify.check_for("https://www.newegg.com/p/ok") is not None

    monkeypatch.setattr(app_module, "_ensure_deals_loaded", lambda: None)
    monkeypatch.setattr(app_module, "_deals_cache", {
        "at": now,
        "data": [{
            "title": "RTX 5070 GPU Deal",
            "link": "https://www.newegg.com/p/ok",
            "source": "Newegg",
            "price": 499.0,
            "was_price": 599.0,
            "discount_pct": 16.7,
            "cat": "gpu",
            "pubDate": "2026-12-25T00:00:00+00:00",
        }],
        "loading": False, "sources": {}, "loaded": True,
    })
    monkeypatch.setattr(deal_reports, "hidden_links", lambda: set())
    monkeypatch.setattr(app_module, "_deal_health", {
        "loaded": True, "entries": {}, "checked_at": None,
        "attempted_at": 0.0, "last_error": None,
    })
    deals = app_module.fetch_deals()
    assert deals and deals[0]["price_check_status"] == "ok"
    _clear_rate()
    client = app.test_client()
    assert client.get("/deals").status_code == 200
    monkeypatch.setenv("DEAL_LINK_TOKEN", "link-secret")
    response = client.post(
        "/api/deal-prices/check",
        headers={"X-Deal-Link-Token": "link-secret"},
    )
    assert response.status_code == 200
    assert response.get_json()["checked"] == 1


# #103: malformed moderation records are sanitized.
def test_malformed_deal_report_records_are_sanitized(tmp_path, monkeypatch):
    path = tmp_path / "reports.json"
    path.write_text(json.dumps([
        {"link": "https://example.com/bad", "reason": "expired", "at": "bad"},
        "not-a-dict",
        {"link": "https://example.com/good", "reason": "expired", "at": 1000},
    ]), encoding="utf-8")
    monkeypatch.setattr(deal_reports, "STORE_FILE", str(path))
    monkeypatch.setattr(deal_reports.upstash, "configured", lambda: False)
    recent = deal_reports.recent(10, now=1001)
    assert [item["link"] for item in recent] == ["https://example.com/good"]
    result = deal_reports.add({
        "link": "https://example.com/new", "title": "New",
        "reason": "wrong_price", "details": "",
    }, now=1001)
    assert result == "added"
    assert len(deal_reports.recent(10, now=1001)) == 2
    monkeypatch.setattr(deal_reports, "HIDDEN_FILE", str(tmp_path / "hidden.json"))
    monkeypatch.setattr(deal_reports, "FILTER_FILE", str(tmp_path / "filters.json"))
    _clear_rate()
    client = app.test_client()
    posted = client.post("/api/deals/report", json={
        "link": "https://example.com/route-new",
        "title": "Route New Deal",
        "reason": "wrong_price",
    })
    assert posted.status_code == 200 and posted.get_json()["ok"] is True
    monkeypatch.setenv("DEAL_LINK_TOKEN", "deal-token")
    listed = client.get(
        "/api/deal-reports",
        headers={"X-Deal-Link-Token": "deal-token"},
    )
    assert listed.status_code == 200
    assert any(
        item["link"] == "https://example.com/route-new"
        for item in listed.get_json()["reports"]
    )
    monkeypatch.setenv("MODERATION_USER", "moduser")
    monkeypatch.setenv("MODERATION_PASSWORD", "modpass")
    auth = base64.b64encode(b"moduser:modpass").decode("ascii")
    admin = client.get(
        "/admin/deal-reports",
        headers={"Authorization": "Basic " + auth},
    )
    assert admin.status_code == 200


# #104: malformed account sessions/magic fields do not crash routes.
def test_malformed_account_stores_are_safe(tmp_path, monkeypatch):
    path = tmp_path / "accounts.json"
    path.write_text(json.dumps([{
        "id": "a1", "email": "a@example.com",
        "sessions": [
            {"hash": accounts._hash("tok"), "expires": "bad"},
            {"hash": "\xe9" * 64, "expires": accounts._now() + 3600},
        ],
        "magic_hash": accounts._hash("magic"),
        "magic_expires": "bad",
        "magic_sends": 5,
    }]), encoding="utf-8")
    monkeypatch.setattr(accounts, "STORE_FILE", str(path))
    monkeypatch.setattr(accounts.upstash, "configured", lambda: False)
    assert accounts.lookup_session("tok") is None
    assert accounts.verify_magic("magic") == (None, None)
    assert accounts.logout("tok") is True
    _clear_rate()
    client = app.test_client()
    assert client.get("/account").status_code == 200
    assert client.get("/api/account").status_code == 401
    assert client.post(
        "/account/verify", data={"token": "magic"}
    ).status_code == 404
    assert client.post(
        "/account/logout", headers={"Cookie": "pcparts_session=tok"}
    ).status_code == 303
    monkeypatch.setattr(accounts.alert_suppression, "is_suppressed", lambda email: False)
    monkeypatch.setattr(accounts.mailer, "enabled", lambda: True)
    monkeypatch.setattr(accounts.mailer, "send", lambda *a, **k: True)
    assert accounts.request_magic("a@example.com", "https://example.com") is True


# #105: push subscribe store failure maps to 503, invalid input to 400.
def test_push_subscribe_store_outage_returns_503(monkeypatch):
    _clear_rate()
    monkeypatch.setattr(push.upstash, "configured", lambda: True)
    monkeypatch.setattr(
        push.upstash, "get_json_strict",
        lambda key: (_ for _ in ()).throw(RuntimeError("down")),
    )
    monkeypatch.setattr(push.upstash, "set_json", lambda key, value: None)
    monkeypatch.setattr(push, "_resolve_host", lambda host: ["142.250.1.1"])
    monkeypatch.setattr(push, "enabled", lambda: True)
    client = app.test_client()
    valid = {
        "endpoint": "https://fcm.googleapis.com/fcm/send/test",
        "keys": {"p256dh": "p" * 20, "auth": "a" * 20},
    }
    assert client.post("/api/push/subscribe", json={"subscription": valid}).status_code == 503
    invalid = {
        "endpoint": "https://evil.example/fcm/send/test",
        "keys": {"p256dh": "p" * 20, "auth": "a" * 20},
    }
    assert client.post("/api/push/subscribe", json={"subscription": invalid}).status_code == 400


# #106: newsletter token routes return 503 on storage failure.
def test_newsletter_token_routes_store_outage_returns_503(monkeypatch):
    _clear_rate()
    monkeypatch.setattr(newsletter, "_load_strict", lambda: None)
    client = app.test_client()
    assert client.get("/newsletter/confirm?token=abc").status_code == 503
    assert client.post("/newsletter/confirm", data={"token": "abc"}).status_code == 503
    assert client.get("/newsletter/unsubscribe?token=abc").status_code == 503
    assert client.post("/newsletter/unsubscribe", data={"token": "abc"}).status_code == 503


# #107: regional compare/category requests include region.
def test_regional_frontend_requests_pass_region():
    compare = Path("templates/compare.html").read_text(encoding="utf-8")
    category = Path("templates/category.html").read_text(encoding="utf-8")
    assert 'params.set("region", REGION)' in compare
    assert '/api/meta/"+CAT+"?region="+encodeURIComponent(REGION)' in category


# #108: edge worker respects no-store and only strips Set-Cookie from cached responses.
def test_edge_worker_respects_no_store_and_live_cookies():
    worker = Path("cloudflare/edge-cache-worker.js").read_text(encoding="utf-8")
    assert "isCacheableResponse(response)" in worker
    assert "if (fromCache) headers.delete(\"Set-Cookie\")" in worker
    assert "no-store" in worker


# #109: image lookup bounds external response bodies.
def test_image_lookup_bounds_response_bodies(monkeypatch):
    class HugeResponse:
        status_code = 200
        headers = {"Content-Type": "text/html"}
        encoding = "utf-8"

        def __init__(self):
            self.read = 0
            self.closed = False

        def raise_for_status(self):
            pass

        def iter_content(self, size):
            for _ in range(100):
                chunk = b"x" * 64 * 1024
                self.read += len(chunk)
                yield chunk

        def close(self):
            self.closed = True

    response = HugeResponse()
    monkeypatch.setattr(images.requests, "get", lambda *a, **k: response)
    assert images._deal_photo("https://slickdeals.net/f/123") is None
    assert response.closed is True
    assert response.read <= images.MAX_HTML_BYTES + 64 * 1024

    response2 = HugeResponse()
    monkeypatch.setattr(images.requests, "get", lambda *a, **k: response2)
    assert images._lookup("Mystery Part", None) == (None, False)
    assert response2.closed is True

    class HeadOnlyResponse(HugeResponse):
        def iter_content(self, size):
            chunk = (
                b'<html><head><meta property="og:image" '
                b'content="https://static.slickdeals.net/a.jpg"></head>'
                + b"x" * (64 * 1024)
            )
            self.read += len(chunk)
            yield chunk
            raise AssertionError("should stop after the head")

    response3 = HeadOnlyResponse()
    monkeypatch.setattr(images.requests, "get", lambda *a, **k: response3)
    assert images._deal_photo("https://slickdeals.net/f/123") == (
        "https://static.slickdeals.net/a.jpg"
    )
    assert response3.closed is True


# #110: deploy check fails when git HEAD cannot be resolved.
def test_check_deploy_fails_without_git_head(monkeypatch, capsys):
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "commit": "abc123def456",  # pragma: allowlist secret
                "started_at": "2026-01-03T00:00:00+00:00",
            }

    monkeypatch.setattr(check_deploy, "head_commit_time", lambda repo_dir: None)
    monkeypatch.setattr(check_deploy, "head_commit", lambda repo_dir: None)
    monkeypatch.setattr(check_deploy.requests, "get", lambda *a, **k: Response())
    assert check_deploy.main(["--base-url", "http://example.test"]) == 1
    output = capsys.readouterr().out
    assert "could not determine the HEAD commit" in output


# #112: concurrent alert suppressions must both persist.
def test_concurrent_alert_suppressions_are_preserved(monkeypatch):
    store = []
    store_lock = threading.Lock()
    barrier = threading.Barrier(2)
    arrivals = {"count": 0}

    def load_suppressed():
        with store_lock:
            first = arrivals["count"] < 2
            if first:
                arrivals["count"] += 1
        if first:
            barrier.wait(timeout=5)
        with store_lock:
            return copy.deepcopy(store)

    def save_suppressed(records):
        assert alerts._SUPPRESSION_MUTATION_LOCK.locked() is False
        with store_lock:
            store[:] = copy.deepcopy(records)
        return True

    monkeypatch.setattr(alerts, "_load_all", lambda: [])
    monkeypatch.setattr(alerts, "_save_checked", lambda records: True)
    monkeypatch.setattr(alerts, "_load_suppressed", load_suppressed)
    monkeypatch.setattr(alerts, "_save_suppressed", save_suppressed)
    errors = []

    def worker(email):
        try:
            alerts.suppress(email)
        except Exception as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(email,))
        for email in ("a@example.com", "b@example.com")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert errors == []
    assert {item["email"] for item in store} == {
        "a@example.com", "b@example.com",
    }


# #113: partial scrape failures fail the CLI and preserve timestamps.
def test_partial_scrape_failure_fails_cli(tmp_path, monkeypatch):
    import scrapers.passmark as passmark
    import scrapers.pcpp as pcpp
    import scrapers.prebuilt as prebuilt

    cache_path = tmp_path / "cache_us.json"
    history_path = tmp_path / "price_history_us.json"
    old = {
        "cpus": [{"name": "Old CPU", "price": 100, "mark": 1000}],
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
        lambda history, region="us": history_writes.append(copy.deepcopy(history)),
    )
    monkeypatch.setattr(
        passmark, "scrape_cpus",
        lambda: (_ for _ in ()).throw(RuntimeError("cpu down")),
    )
    monkeypatch.setattr(passmark, "scrape_gpus", lambda: [{
        "name": "GeForce RTX 5070", "price": 500, "score": 20000,
    }])
    monkeypatch.setattr(pcpp, "scrape_parts", lambda region="us": {
        "storage": [{"name": "SSD", "price": 50, "capacity_gb": 1000}],
    })
    monkeypatch.setattr(pcpp, "scrape_cpu_cores", lambda region="us": [])
    monkeypatch.setattr(pcpp, "scrape_gpu_specs", lambda region="us": [])
    monkeypatch.setattr(prebuilt, "scrape_prebuilts", lambda: [])
    original_scrape = cache._do_scrape
    captured = {}

    def scrape(region="us"):
        result = original_scrape(region)
        captured["status"] = result
        return result

    monkeypatch.setattr(cache, "_do_scrape", scrape)
    assert refresh_data.main(["--region", "us"]) == 1
    status = captured["status"]
    assert status["ok"] is False
    assert status["partial"] is True
    assert status["stale"] is True
    saved = json.loads(cache_path.read_text(encoding="utf-8"))
    assert saved["_saved_at"] == 123.0
    assert saved["_saved_at_iso"] == "2026-01-01T00:00:00"
    assert saved["_partial_refresh"] is True
    assert history_writes
    assert "cpus" not in history_writes[0][-1]["prices"]
    assert "storage" in history_writes[0][-1]["prices"]


# #114: a slow load_checks read cannot clobber a newer check write.
def test_deal_verify_stale_load_does_not_clobber_cache(monkeypatch):
    monkeypatch.setattr(deal_verify, "_CACHE", {"at": 0.0, "checks": {}})
    started = threading.Event()
    release = threading.Event()
    store = {"link": {"checked_at": 1000, "price": 100, "status": "ok"}}

    def slow_load():
        if not started.is_set():
            started.set()
            release.wait(timeout=5)
            return copy.deepcopy({"link": {"checked_at": 1000, "price": 100, "status": "ok"}})
        return copy.deepcopy(store)

    monkeypatch.setattr(deal_verify, "_load", slow_load)
    result = []
    reader = threading.Thread(target=lambda: result.append(deal_verify.load_checks()))
    reader.start()
    assert started.wait(timeout=5)
    with deal_verify._LOCK:
        new_checks = {"link": {"checked_at": 1001, "price": 90, "status": "ok"}}
        store.update(new_checks)
        deal_verify._CACHE.update(
            at=0.0, checks=copy.deepcopy(new_checks),
            generation=deal_verify._CACHE.get("generation", 0) + 1,
        )
    release.set()
    reader.join(timeout=5)
    assert result and result[0]["link"]["price"] == 90
    assert deal_verify._CACHE["checks"]["link"]["price"] == 90


# #115: extra shipping-threshold phrasings are skipped.
def test_price_parser_extra_threshold_phrasings():
    assert parse_price("Mouse Pad - Orders $20+ Ship Free") is None
    assert parse_price("Cable $35+ Free Shipping") is None
    assert parse_price("Spend Over $50 - Cable") is None


# #116: waiters retry loading if the first loader fails.
def test_ensure_deals_loaded_waiter_retries_after_loader_failure(monkeypatch):
    snapshot = {
        "_saved_at": 123.0,
        "deals": [{
            "title": "Persisted GPU", "link": "https://example.com/gpu",
            "price": 499.99,
        }],
        "sources": {},
    }
    started = threading.Event()
    release = threading.Event()
    calls = []
    calls_lock = threading.Lock()

    def fake_load():
        with calls_lock:
            calls.append(1)
            attempt = len(calls)
        if attempt == 1:
            started.set()
            release.wait(timeout=5)
            raise RuntimeError("transient snapshot failure")
        return snapshot, False

    monkeypatch.setattr(app_module.deal_store, "load_with_status", fake_load)
    monkeypatch.setattr(app_module, "_deals_cache", {
        "at": 0, "data": [], "loading": False, "sources": {}, "loaded": False,
    })
    monkeypatch.setattr(app_module, "_deals_load_event", None)
    loader_errors, waiter_errors = [], []

    def loader():
        try:
            app_module._ensure_deals_loaded()
        except Exception as exc:
            loader_errors.append(exc)

    def waiter():
        try:
            app_module._ensure_deals_loaded()
        except Exception as exc:  # pragma: no cover - asserted below
            waiter_errors.append(exc)

    first = threading.Thread(target=loader)
    first.start()
    assert started.wait(timeout=5)
    second = threading.Thread(target=waiter)
    second.start()
    time.sleep(0.1)
    release.set()
    first.join(timeout=5)
    second.join(timeout=5)
    assert len(loader_errors) == 1
    assert waiter_errors == []
    assert app_module._deals_cache["data"][0]["title"] == "Persisted GPU"
    assert len(calls) >= 2
