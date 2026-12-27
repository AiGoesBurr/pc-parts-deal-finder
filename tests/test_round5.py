import copy
import gzip
import io
import json
import os
import re
import sys
import threading
import types
from pathlib import Path

import pytest

import accounts
import alerts
import app as app_module
import autobuild
import cache
import deal_health
import deal_reports
import deal_verify
import images
import newegg_quote
import newsletter
import push
import ranking
import store_sync
from app import app
from deal_text import parse_price
from scripts import (
    collect_images, gather_images, import_images, import_modern_parts,
    import_newegg, refresh_data,
)
from scrapers import passmark, prebuilt, techpowerup


def _clear_rate():
    app_module._RATE_BUCKETS.clear()


# #159: fresh checkouts without a runtime deal_health.json are healthy.
def test_health_ok_when_deal_health_file_absent(tmp_path, monkeypatch):
    now = app_module._time.time()
    monkeypatch.setattr(app_module, "DEAL_HEALTH_PATH", str(tmp_path / "missing.json"))
    monkeypatch.setattr(app_module, "_deal_health", {
        "loaded": False, "entries": {}, "summary": {}, "checked_at": None,
        "running": False, "attempted_at": 0.0, "last_error": None,
    })
    monkeypatch.setattr(
        app_module, "cache_metadata",
        lambda region="us": {
            "available": True, "saved_at": now, "saved_at_iso": "now",
            "counts": {"cpus": 1},
        },
    )
    monkeypatch.setattr(app_module, "is_scraping", lambda region=None: False)
    response = app.test_client().get("/health")
    assert response.status_code == 200
    body = response.get_json()
    assert body["deal_links"]["stored"] == 0
    assert "error" not in body["deal_links"]


# #163: cold link-health check preserves persisted entries.
def test_deal_health_check_merges_existing_entries_on_cold_start(tmp_path, monkeypatch):
    path = tmp_path / "deal_health.json"
    existing = {"example.com/existing": {
        "link": "https://example.com/existing", "status": "dead",
        "http_status": 404, "checked_at": 100.0, "errors": 0,
    }}
    path.write_text(json.dumps(existing), encoding="utf-8")
    monkeypatch.setattr(app_module, "DEAL_HEALTH_PATH", str(path))
    monkeypatch.setattr(app_module, "_deal_health", {
        "loaded": False, "entries": {}, "summary": {}, "checked_at": None,
        "running": False, "attempted_at": 0.0, "last_error": None,
    })
    monkeypatch.setattr(app_module, "_ensure_deals_loaded", lambda: None)
    monkeypatch.setattr(app_module, "_deals_cache", {
        "at": 0, "data": [], "loading": False, "sources": {}, "loaded": True,
    })
    seen = {}

    def fake_check(deals, previous=None, **kwargs):
        seen["previous"] = copy.deepcopy(previous)
        return {"example.com/new": {
            "link": "https://example.com/new", "status": "alive",
            "http_status": 200, "checked_at": 200.0, "errors": 0,
        }}, {"checked": 1}

    monkeypatch.setattr(deal_health, "check_deals", fake_check)
    app_module._run_deal_health_check()
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "example.com/existing" in seen["previous"]
    assert set(saved) == {"example.com/existing", "example.com/new"}


# #123: unsupported regions never start scrapes or show up as available.
def test_unsupported_region_does_not_scrape(monkeypatch):
    calls = []
    monkeypatch.setattr(cache, "_do_scrape", lambda region="us": calls.append(region))
    assert cache.get_data(region="fr") is None
    assert calls == []
    assert app_module._available_regions() == ["us", "uk", "ca", "au", "de"]


# #169: cookie region is honored and redirects stay regional.
def test_saved_region_cookie_and_regional_redirects():
    _clear_rate()
    client = app.test_client()
    client.set_cookie("region", "uk")
    html = client.get("/").get_data(as_text=True)
    assert 'const CURRENT_REGION = "uk";' in html
    assert "£" in html or "\\u00a3" in html
    client.delete_cookie("region")
    response = client.get("/uk/category/notacat")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/uk/")
    response = client.post("/de/account/logout")
    assert response.status_code == 303
    assert response.headers["Location"].endswith("/de/")


# #170: canonical/hreflang/sitemap/OG metadata consistency.
def test_seo_metadata_consistency(monkeypatch):
    _clear_rate()
    client = app.test_client()
    html = client.get("/uk/compare?cat=gpu").get_data(as_text=True)
    match = re.search(r'<link rel="canonical" href="([^"]+)"', html)
    assert match and match.group(1).endswith("/uk/compare?cat=gpu")
    html = client.get("/deals").get_data(as_text=True)
    assert 'hreflang="en-GB"' not in html
    core = client.get("/sitemap-core.xml").get_data(as_text=True)
    assert "/newsletter" not in core
    monkeypatch.setattr(app_module, "verified_image_url", lambda name: None)
    monkeypatch.setattr(app_module, "verified_image_info", lambda name: None)
    html = client.get("/uk/part/gpu/intel-arc-b580").get_data(as_text=True)
    assert 'property="og:image" content="http://localhost/uk/api/og/gpu/intel-arc-b580.png"' in html


# #145/#180/#171: regional currency and PSU quality gates.
def test_best_under_currency_and_psu_quality_gates():
    _clear_rate()
    client = app.test_client()
    html = client.get("/uk/best/gpu/under/500").get_data(as_text=True)
    assert "£500" in html
    assert "$500" not in html
    for path in ("/best/psu/under/60", "/cheapest/psu"):
        html = client.get(path).get_data(as_text=True)
        assert "Raidmax" not in html
        assert "Apevia" not in html


# #143/#155/#182: price parser regressions.
def test_parse_price_thresholds_preorder_and_shipping():
    assert parse_price("Save $100 with $500 purchase") is None
    assert parse_price("Get $50 off $200 order") is None
    assert parse_price("Save $100 with $500 minimum purchase") is None
    assert parse_price("Save up to $100 on Samsung monitors") is None
    assert parse_price("RTX GPU Pre-Order $749.99") == 749.99
    assert parse_price("PC $2499.99 + Free Shipping") == 2499.99
    assert parse_price("Cable $35+ Free Shipping") is None


# #181/#165: ranking CPU/motherboard/storage gaps.
def test_ranking_gaps_and_storage_mislabel_guard():
    for name in ("Intel Core i5-12500HL", "Intel Core i5-13600HE", "Intel Core i7-13800HRE"):
        assert ranking.cpu_socket(name) is None
        assert not ranking.is_current_cpu(name)
        assert not ranking.is_eligible("cpu", {"name": name, "price": 300, "mark": 30000})
    keys = {ranking.cpu_model_key(n) for n in (
        "Intel Core i5-1035G1", "Intel Core i5-1035G4", "Intel Core i5-1035G7",
    )}
    assert len(keys) == 3
    assert ranking.board_ram_type({"socket": "LGA1700", "name": "Board"}) == "DDR5"
    assert ranking.board_ram_type({"socket": "LGA1700", "name": "Board /D5"}) == "DDR5"
    assert ranking.board_ram_type({"socket": "LGA1700", "name": "Board D4"}) == "DDR4"
    hdd = {
        "name": 'WD Red Plus 4TB 3.5" 5400RPM SATA Internal Hard Disk Drive - WD40EFZZ',
        "storage_type": "SSD", "capacity_gb": 4000, "price": 79.99,
    }
    assert not ranking.is_eligible("storage", hdd)


# #142: component titles mentioning "gaming PC" classify correctly.
def test_component_and_prebuilt_classification():
    cases = [
        ("GAMDIAS E-ATX Mid-Tower Gaming PC Case TALOS P1A $50", "case"),
        ("Gaming PC Case Mid-Tower ATX", "case"),
        ("Gaming PC Mid-Tower Case with Tempered Glass", "case"),
        ("GAMDIAS ATX 3.1 & PCIe 5.1 850W Bronze PSU, 850W Gaming Power Supply, 80+ Bronze ATX Gold 12V Power Supplies for Gaming PC Desktop Computers and Active PFC $35", "psu"),
    ]
    for title, expected in cases:
        assert app_module._is_pc_part(title)
        assert app_module._deal_category(title) == expected
        deal = {"title": title, "cat": "prebuilt"}
        app_module._correct_deal_category(deal)
        assert deal["cat"] == expected
    prebuilt_title = (
        "Skytech Gaming PC with Keyboard and Mouse, Ryzen 5 5600, "
        "RTX 4060, 16GB RAM, 1TB SSD $799"
    )
    assert app_module._is_pc_part(prebuilt_title)
    assert app_module._deal_category(prebuilt_title) == "prebuilt"


# #144: dedupe recomputes discount when lower-priced duplicate omits it.
def test_dedupe_recomputes_discount_for_lower_duplicate():
    deals = [
        {"title": "Corsair Vengeance DDR5 32GB desktop memory kit",
         "source": "Slickdeals", "price": 100, "was_price": 120,
         "discount_pct": 16.7, "link": "a"},
        {"title": "Corsair Vengeance DDR5 32GB desktop memory kit",
         "source": "Slickdeals", "price": 80, "was_price": None,
         "discount_pct": None, "link": "b"},
    ]
    result = app_module._dedupe_deals(deals)
    assert result[0]["price"] == 80
    assert result[0]["discount_pct"] == 33.3


# #132/#175: Newegg quote variant matching and catalog-price cache key.
def test_newegg_quote_variants_and_cache_key(monkeypatch):
    newegg_quote._CACHE.clear()
    assert not newegg_quote._matches(
        "memory", "Corsair Vengeance 32 GB DDR5 32GB",
        {"WebDescription": "CORSAIR Vengeance 32GB DDR4-3200 Desktop Memory",
         "Price": {"FinalPrice": 60}},
    )
    query = newegg_quote.query_for_part(
        "storage", {"name": "ADATA Falcon", "capacity_gb": 2000},
    )
    assert "2TB" in query
    small = {"WebDescription": "ADATA Falcon 512GB SATA SSD",
             "Price": {"FinalPrice": 40}, "ItemNumber": "1"}
    large = {"WebDescription": "ADATA Falcon 2TB SATA SSD",
             "Price": {"FinalPrice": 100}, "ItemNumber": "2"}
    assert newegg_quote._pick_product("storage", query, [small, large])["ItemNumber"] == "2"
    psu_query = newegg_quote.query_for_part(
        "psu", {"name": "Corsair RM850x", "wattage": 850},
    )
    assert "850W" in psu_query
    assert newegg_quote._pick_product("psu", psu_query, [
        {"WebDescription": "Corsair RM650x 650W Gold PSU",
         "Price": {"FinalPrice": 80}, "ItemNumber": "1"},
        {"WebDescription": "Corsair RM850x 850W Gold PSU",
         "Price": {"FinalPrice": 120}, "ItemNumber": "2"},
    ])["ItemNumber"] == "2"

    monkeypatch.setenv("NEWEGG_LIVE_QUOTE", "1")

    def fake_quote(category, part):
        price = part["catalog_price"] - 10
        return {
            "category": category, "label": category, "name": part["name"],
            "catalog_price": part["catalog_price"], "matched": True,
            "price": price, "difference": -10, "stock": "in_stock",
            "stock_label": "In stock", "item_number": "x",
            "url": "https://www.newegg.com/p/x", "description": "x",
        }

    monkeypatch.setattr(newegg_quote, "_quote_part", fake_quote)
    first = newegg_quote.quote({"cpu": {"name": "Test CPU", "catalog_price": 500}})
    second = newegg_quote.quote({"cpu": {"name": "Test CPU", "catalog_price": 400}})
    assert first["estimated_total"] == 490
    assert second["estimated_total"] == 390


# #161/#133/#176: alert resubscribe safety, malformed records and digest unsubscribe.
def test_alert_resubscribe_safety_and_digest_unsubscribe(tmp_path, monkeypatch):
    monkeypatch.setattr(alerts, "STORE_FILE", str(tmp_path / "alerts.json"))
    monkeypatch.setattr(alerts.upstash, "configured", lambda: False)
    monkeypatch.setattr(alerts, "CONFIRMATION_COOLDOWN", 0)
    monkeypatch.setattr(alerts, "EMAIL_CONFIRMATION_COOLDOWN", 0)
    monkeypatch.setattr(alerts, "_send_confirmation", lambda record, base: (True, ""))
    kwargs = dict(email="a@example.com", cat="gpu", name="RTX 5070",
                  region="us", slug="rtx-5070", base_url="https://example.com")
    assert alerts.subscribe(target=500, **kwargs)[0]
    initial = alerts._load_all()[0]
    assert alerts.confirm(initial["token"])
    assert alerts.subscribe(target=900, **kwargs)[0]
    updated = alerts._load_all()[0]
    assert updated["confirmed"] is True and updated["target"] == 500
    assert updated["pending_target"] == 900
    confirmed = alerts.confirm(updated["pending_token"])
    assert confirmed and confirmed["target"] == 900
    # A throttled new distinct alert must not leave an orphan record.
    monkeypatch.setattr(alerts, "EMAIL_CONFIRMATION_COOLDOWN", 300)
    assert alerts.subscribe("b@example.com", "gpu", "RTX 5070", 500, "us",
                            "rtx-5070", "https://example.com")[0]
    assert alerts.subscribe("b@example.com", "gpu", "RTX 5080", 600, "us",
                            "rtx-5080", "https://example.com")[0]
    assert len([r for r in alerts._load_all() if r["email"] == "b@example.com"]) == 1

    # Malformed / NaN records are dropped rather than crashing jobs.
    alerts._save_all([
        {"email": "bad@example.com", "confirmed": False, "created_at": "bad"},
        {"email": "nan@example.com", "cat": "cpu", "name": "CPU",
         "token": "n", "slug": "cpu", "target": float("nan"), "confirmed": True},
    ])
    assert alerts._load_all() == []
    assert alerts.run(lambda cat, name, region: 1, "https://example.com")["sent"] == 0

    # Multi-alert digest one-click unsubscribe removes all alerts for address.
    alerts._save_all([
        {"email": "d@example.com", "cat": "cpu", "name": "CPU A", "target": 200,
         "confirmed": True, "token": "a", "slug": "cpu-a", "region": "us"},
        {"email": "d@example.com", "cat": "gpu", "name": "GPU B", "target": 300,
         "confirmed": True, "token": "b", "slug": "gpu-b", "region": "uk"},
    ])
    sent = []
    monkeypatch.setattr(
        alerts, "_send",
        lambda *args, **kwargs: sent.append(args) or (True, ""),
    )
    assert alerts.digest(lambda cat, name, region: 100, "https://example.com",
                         now=1_000_000)["sent"] == 1
    digest_token = sent[0][4]
    assert digest_token == "digest:a"
    assert alerts.unsubscribe(digest_token) is True
    assert alerts._load_all() == []


def test_alert_email_regional_currency_and_links(tmp_path, monkeypatch):
    monkeypatch.setattr(alerts, "STORE_FILE", str(tmp_path / "alerts.json"))
    monkeypatch.setattr(alerts.upstash, "configured", lambda: False)
    monkeypatch.setattr(alerts, "RESEND_KEY", "key")
    monkeypatch.setattr(alerts, "FROM_EMAIL", "alerts@example.com")
    captured = {}
    monkeypatch.setattr(
        alerts, "_send",
        lambda email, subject, html, text, token, base_url=None, region="us":
            captured.update(subject=subject, html=html, text=text, token=token,
                            base_url=base_url, region=region) or (True, ""),
    )
    record = {
        "email": "a@example.com", "name": "RTX 5070", "target": 500,
        "token": "tok", "cat": "gpu", "slug": "rtx-5070", "region": "uk",
    }
    assert alerts._send_alert(record, 450, "https://example.com")[0]
    assert "£450.00" in captured["text"] and "£500.00" in captured["text"]
    assert "https://example.com/uk/part/gpu/rtx-5070" in captured["html"]
    assert "https://example.com/uk/alerts/manage?token=tok" in captured["html"]
    assert captured["region"] == "uk"


# #134: newsletter suppression, malformed fields and concurrent send safety.
def test_newsletter_suppression_and_concurrent_send(tmp_path, monkeypatch):
    monkeypatch.setattr(newsletter, "STORE_FILE", str(tmp_path / "newsletter.json"))
    monkeypatch.setattr(newsletter.upstash, "configured", lambda: False)
    alerts._save_suppressed([
        {"email": "bounced@example.com", "reason": "bounce", "at": 1},
    ])
    monkeypatch.setattr(alerts, "_suppressed_emails",
                        lambda: {"bounced@example.com"})
    assert newsletter._save([
        {"email": "bounced@example.com", "token": "t1", "confirmed": True},
        {"email": "ok@example.com", "token": "t2", "confirmed": True},
    ])
    sent = []

    def slow_send(to, subject, body, text, token, base_url=None):
        sent.append(to)
        newsletter.time.sleep(0.05)
        return True

    monkeypatch.setattr(newsletter, "_send_email", slow_send)
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(newsletter.send_weekly(
            [{"title": "Deal", "link": "https://example.com", "price": 10}],
            "https://example.com",
        )))
        for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert sent == ["ok@example.com"]
    assert sum(r.get("sent", 0) for r in results) == 1

    # Malformed confirmation_sends does not crash subscribe.
    newsletter._save([{
        "email": "bad@example.com", "token": "old", "confirmed": False,
        "created_at": newsletter.time.time(), "confirmation_sends": 5,
        "confirmation_sent_at": "bad",
    }])
    monkeypatch.setattr(newsletter, "_send_email", lambda *a, **k: True)
    assert newsletter.subscribe("bad@example.com", "https://example.com") not in (None, False)


# #162: failed magic-link rollback preserves concurrent account state.
def test_magic_link_rollback_preserves_concurrent_state(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "STORE_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.setattr(accounts.upstash, "configured", lambda: False)
    monkeypatch.setattr(accounts.alert_suppression, "is_suppressed", lambda email: False)
    sent = []
    monkeypatch.setattr(accounts.mailer, "enabled", lambda: True)
    monkeypatch.setattr(
        accounts.mailer, "send",
        lambda to, subject, body, text, headers=None: sent.append(text) or True,
    )
    assert accounts.request_magic("a@example.com", "https://example.com")
    token = re.search(r"token=([A-Za-z0-9_-]+)", sent[0]).group(1)
    record, session = accounts.verify_magic(token)
    assert record and session
    assert accounts.save_state(session, {
        "region": "uk", "region_set": True, "watchlist": [], "saved_builds": [],
    })
    failure_started = threading.Event()
    failure_release = threading.Event()

    def blocking_failing_send(*args, **kwargs):
        failure_started.set()
        failure_release.wait(timeout=5)
        return False

    monkeypatch.setattr(accounts.mailer, "send", blocking_failing_send)
    monkeypatch.setattr(accounts, "MAGIC_EMAIL_COOLDOWN", 0)
    result = []
    worker = threading.Thread(
        target=lambda: result.append(
            accounts.request_magic("a@example.com", "https://example.com")
        )
    )
    worker.start()
    assert failure_started.wait(timeout=5)
    assert accounts.save_state(session, {
        "region": "ca", "region_set": True, "watchlist": [], "saved_builds": [],
    })
    failure_release.set()
    worker.join(timeout=5)
    assert result == [False]
    stored = accounts._load_strict()[0]
    assert stored["state"]["region"] == "ca"
    assert "magic_hash" not in stored


# #146: broken redirects and non-redirect 3xx are not alive.
def test_deal_health_redirect_classification(monkeypatch):
    monkeypatch.setattr(deal_health, "_public_url", lambda url: True)
    monkeypatch.setattr(deal_health, "_pinned_get", lambda url, timeout: (301, None))
    assert deal_health._check_one("https://example.com/x", 1) == ("blocked", 301)
    monkeypatch.setattr(deal_health, "_pinned_get", lambda url, timeout: (304, None))
    assert deal_health._check_one("https://example.com/x", 1) == ("unknown", 304)


# #149: failed deal refresh uses backoff instead of tight loop.
def test_deal_refresh_failure_backoff(monkeypatch):
    now = app_module._time.time()
    monkeypatch.setattr(app_module, "_deals_cache", {
        "at": now - 1000, "data": [{"title": "Old", "link": "https://example.com/x"}],
        "loading": False, "sources": {}, "loaded": True,
        "attempted_at": now, "fail_count": 2,
    })
    spawned = []
    monkeypatch.setattr(
        app_module, "_threading",
        types.SimpleNamespace(
            Thread=lambda *a, **k: spawned.append((a, k)) or types.SimpleNamespace(start=lambda: None),
            Lock=threading.Lock, Event=threading.Event, RLock=threading.RLock,
        ),
    )
    monkeypatch.setattr(app_module.deal_reports, "hidden_links", lambda: set())
    app_module.fetch_deals()
    assert spawned == []


# #150: autobuild cache key changes when contents change at same timestamp.
def test_autobuild_cache_key_tracks_content_changes(monkeypatch):
    monkeypatch.setattr(autobuild, "_results", {})
    cache_data = {
        "cpus": [{"name": "AMD Ryzen 5 7600", "price": 100, "mark": 20000, "tdp": 65}],
        "gpus": [{"name": "GeForce RTX 5060", "price": 250, "score": 15000}],
        "motherboard": [{"name": "B650", "socket": "AM5", "form_factor": "ATX",
                         "max_ram_gb": 128, "price": 60}],
        "memory": [{"name": "DDR5 32GB", "module_type": "DDR5", "capacity_gb": 32,
                    "price": 50, "price_per_gb": 1.56}],
        "storage": [{"name": "Samsung 990 Pro", "storage_type": "SSD",
                     "interface": "M.2 (M)", "form_factor": "M.2-2280",
                     "capacity_gb": 1000, "price": 40, "price_per_gb": 0.04}],
        "psu": [{"name": "SeaSonic FOCUS GX-650", "wattage": 650,
                 "price": 40, "efficiency": "80+ Gold", "atx_version": "3.1"}],
        "case": [{"name": "ATX Case", "form_factor": "ATX Mid Tower", "price": 30}],
        "cooler": [{"name": "Cooler", "price": 20}],
        "_saved_at": 100, "_region": "us",
    }
    first = autobuild.build_within_budget(cache_data, 700)
    changed = copy.deepcopy(cache_data)
    changed["gpus"][0]["price"] = 220
    second = autobuild.build_within_budget(changed, 700)
    assert first["ok"] and second["ok"]
    assert first["total"] == 590 and second["total"] == 560


# #147/#179: optimistic_update burst success and remote lock usage.
def test_optimistic_update_concurrent_burst():
    records = []
    lock = threading.Lock()

    def load():
        return copy.deepcopy(records)

    def save(items):
        records[:] = copy.deepcopy(items)
        return True

    results = []
    barrier = threading.Barrier(12)

    def run(i):
        barrier.wait(timeout=5)
        results.append(store_sync.optimistic_update(
            load, save, lambda items: (i, items + [i]), lock, None, None,
        ))

    threads = [threading.Thread(target=run, args=(i,)) for i in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert sorted(results) == list(range(12))
    assert sorted(records) == list(range(12))


def test_optimistic_update_uses_remote_lock(monkeypatch):
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "https://example.upstash.io")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "token")
    monkeypatch.setattr(store_sync.upstash, "configured", lambda: True)
    calls = []
    monkeypatch.setattr(
        store_sync.upstash, "set_nx",
        lambda key, value, ttl=15: calls.append(("nx", key)) or True,
    )
    monkeypatch.setattr(
        store_sync.upstash, "release_lock",
        lambda key, value: calls.append(("release", key)) or True,
    )
    records = [{"x": 1}]
    result = store_sync.optimistic_update(
        lambda: copy.deepcopy(records),
        lambda items: records.__setitem__(slice(None), items) or True,
        lambda items: ("ok", items + [{"x": 2}]),
        threading.Lock(), None, None, remote_lock_key="pcparts:test",
    )
    assert result == "ok"
    assert [c[0] for c in calls] == ["nx", "release"]
    assert len(records) == 2


# #126/#167: token route limits and account JSON no-store headers.
def test_account_json_headers_and_token_rate_limits():
    _clear_rate()
    client = app.test_client()
    response = client.get("/api/account")
    assert response.status_code == 401
    assert response.headers["Cache-Control"] == "no-store"
    assert "Cookie" in response.headers.get("Vary", "")
    _clear_rate()
    statuses = [client.get("/account").status_code for _ in range(25)]
    assert 429 in statuses
    _clear_rate()
    statuses = [
        client.get(f"/newsletter/confirm?token=bogus{i}").status_code
        for i in range(25)
    ]
    assert 429 in statuses


# #127: spoofed client-IP headers cannot bypass rate limits.
def test_spoofed_client_ip_headers_do_not_bypass_limits(monkeypatch):
    monkeypatch.setenv("SITE_URL", "https://pc-parts-an-deals.foo")
    _clear_rate()
    client = app.test_client()
    # Direct Render origin host is rejected aside from /health.
    assert client.get(
        "/api/autobuild?budget=1000",
        base_url="https://pc-parts-an-deals.foo",
    ).status_code == 200
    statuses = []
    for i in range(25):
        statuses.append(client.get(
            "/api/autobuild?budget=1000",
            headers={"CF-Connecting-IP": f"203.0.113.{i}",
                     "True-Client-IP": f"198.51.100.{i}"},
        ).status_code)
    assert 429 in statuses
    assert client.get(
        "/", base_url="https://pc-parts-an-deals.onrender.com",
    ).status_code == 400


# #168/#188/#185/#173/#172: template copy/script/URL safety.
def test_template_privacy_localstorage_and_min_off():
    _clear_rate()
    client = app.test_client()
    watch = client.get("/watchlist").get_data(as_text=True)
    assert "not uploaded" not in watch
    assert "browser only" not in watch.lower()
    saved = client.get("/savedbuilds").get_data(as_text=True)
    assert "no account needed" not in saved.lower()
    home = client.get("/").get_data(as_text=True)
    assert "if (HAS_ACCOUNT_COOKIE) sync(false);" in home
    assert "const HAS_ACCOUNT_COOKIE = false;" in home
    category = client.get("/category/cpu").get_data(as_text=True)
    assert "showHistory(decodeURIComponent" not in category
    assert "toggleWatch(CAT, decodeURIComponent" not in category
    assert 'JSON.parse(localStorage.getItem("watchlist")' not in category
    for value in ("inf", "-inf", "1e309", "nan"):
        assert client.get(f"/deals?min_off={value}").status_code == 200
    row = client.get("/api/data/cpu?limit=5&region=us&names=AMD%20Ryzen%207%209800X3D").get_json()
    assert len(row["rows"]) <= 1


# #139/#184: malformed image cache and image-script SSRF guards.
def test_images_malformed_store_and_public_url_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(images, "CACHE_PATH", str(tmp_path / "images_v2.json"))
    (tmp_path / "images_v2.json").write_text(
        json.dumps({"part|": {"url": "", "at": "bad"}}), encoding="utf-8",
    )
    monkeypatch.setattr(images, "_store", None)
    monkeypatch.setattr(images, "_lookup", lambda name, link: (None, True))
    assert images.find_photo("Part") is None
    assert gather_images._public_url("http://2130706433/") is None
    assert gather_images._public_url("https://localtest.me/") is None
    with pytest.raises(ValueError):
        collect_images.download_bytes("http://127.0.0.1/image.png")
    assert import_images._valid_url("http://example.com/a.jpg") is False
    assert import_images._valid_url("https://127.0.0.1/a.jpg") is False


# #148/#157/#131: scraper validation, bounded bodies and failure raising.
def test_scraper_validation_and_capped_bodies(monkeypatch):
    class NoTableResponse:
        status_code = 200
        headers = {}
        encoding = "utf-8"
        content = b"<html><body>No tables</body></html>"

        def raise_for_status(self):
            return None

        def close(self):
            pass

    monkeypatch.setattr(
        techpowerup.requests, "get",
        lambda *a, **k: NoTableResponse(),
    )
    with pytest.raises(ValueError):
        techpowerup.scrape_cpu_cores()

    class HugeResponse:
        status_code = 200
        headers = {}
        encoding = "utf-8"

        def raise_for_status(self):
            return None

        def iter_content(self, size):
            for _ in range(250):
                yield b"x" * (size * 2)

        def close(self):
            pass

    monkeypatch.setattr(
        prebuilt.requests, "get", lambda *a, **k: HugeResponse(),
    )
    with pytest.raises((RuntimeError, ValueError)):
        prebuilt.scrape_prebuilts()

    calls = []
    monkeypatch.setattr(passmark.time, "sleep", lambda *_: None)

    def fake_get(url, **kwargs):
        calls.append(url)
        if "intel" in url:
            raise RuntimeError("blocked")
        return NoTableResponse()

    monkeypatch.setattr(passmark.requests, "get", fake_get)
    with pytest.raises(RuntimeError):
        passmark.scrape_cpus()


# #164/#165/#166/#183: cache merge, importer parsing, gzip support and names.
def test_cache_importers_and_prebuilt_names(tmp_path, monkeypatch):
    payload = {"case": [{"name": "Old Case", "price": 50}]}
    cache._merge_modern_parts(payload, {"case": [{"name": "Curated Case", "price": 80}]})
    assert {row["name"] for row in payload["case"]} == {"Old Case", "Curated Case"}

    hdd = import_modern_parts.parse_storage({
        "Name": 'WD Red Plus 4TB 3.5" 5400RPM SATA Internal Hard Disk Drive',
        "Price": "$79.99",
    })
    assert hdd["storage_type"] == "HDD"
    assert hdd["interface"] == "SATA 6 Gb/s"
    sas = import_modern_parts.parse_storage({
        "Name": 'Dell 3TB 7.2K RPM 3.5" SAS HDD', "Price": "$59.99",
    })
    assert sas["storage_type"] == "HDD" and sas["interface"] == "SAS"
    ssd = import_modern_parts.parse_storage({
        "Name": "Samsung 990 PRO 2TB NVMe SSD", "Price": "$149.99",
    })
    assert ssd["storage_type"] == "SSD"
    assert import_newegg.parse_storage({
        "Name": "Refurbished WD Red Plus 4TB Hard Disk Drive", "Price": "$59.99",
    }) is None

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (tmp_path / "datasets").mkdir()
    with gzip.open(data_dir / "cache_us.json.gz", "wt", encoding="utf-8") as handle:
        json.dump({"storage": [], "psu": []}, handle)
    monkeypatch.setattr(import_modern_parts, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(import_modern_parts, "DATASETS_DIR", str(tmp_path / "datasets"))
    csv_path = tmp_path / "parts.csv"
    csv_path.write_text(
        "category,name,brand,price,capacity_gb,storage_type,interface,form_factor,wattage,efficiency,modular\n"
        "storage,WD Red Plus 4TB Hard Disk Drive,WD,79.99,4000,,SATA,,,,\n",
        encoding="utf-8",
    )
    assert import_modern_parts.main([str(csv_path)]) == 0
    with gzip.open(data_dir / "cache_us.json.gz", "rt", encoding="utf-8") as handle:
        rows = json.load(handle)["storage"]
    assert rows and rows[0]["storage_type"] == "HDD"

    monkeypatch.setattr(import_newegg, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(import_newegg, "ROOT", str(tmp_path))
    newegg_csv = tmp_path / "newegg_storage.csv"
    newegg_csv.write_text(
        '"Name","Price","Rating","Promo","Link"\n'
        '"WD Red Plus 4TB 3.5 5400RPM SATA Hard Disk Drive","79.99","","","https://example.com/hdd"\n',
        encoding="utf-8",
    )
    assert import_newegg.main([str(newegg_csv)]) == 0
    with gzip.open(data_dir / "cache_us.json.gz", "rt", encoding="utf-8") as handle:
        rows = json.load(handle)["storage"]
    assert any(row["source"] == "Newegg" for row in rows)

    assert prebuilt._normalize_name("CyberPowerPC Gaming PC $999.99") == "CyberPowerPC Gaming PC"
    assert prebuilt._normalize_name("CyberPowerPC Gaming PC $1099.99 + Free Shipping") == "CyberPowerPC Gaming PC"


# #152: part slug/indexable caches evict per entry rather than clearing all.
def test_part_cache_eviction_is_incremental(monkeypatch):
    monkeypatch.setattr(app_module, "_PART_SLUG_CACHE", {})
    data = {"_saved_at": 1, "cpus": [{"name": "CPU A"}]}
    monkeypatch.setattr(app_module, "cache_metadata", lambda region="us": {"saved_at": 1})
    monkeypatch.setattr(app_module, "get_data", lambda region="us": data)
    for region in cache.SUPPORTED_REGIONS:
        app_module._part_slug_sets(region)
    assert len(app_module._PART_SLUG_CACHE) == len(cache.SUPPORTED_REGIONS)


# #140: edge worker canonicalizes query keys and skips loading HTML.
def test_edge_worker_canonical_query_and_loading():
    worker = Path("cloudflare/edge-cache-worker.js").read_text(encoding="utf-8")
    assert "function canonicalQuery" in worker
    assert "isDealsLoading(body)" in worker
    assert "isDealsLoading(html)" in worker
    assert "KNOWN_REGIONS" in worker


# #122: expired shared caches use a single-flight refresh.
def test_shared_cache_single_flight(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    calls = []

    def slow_load(key, path):
        calls.append(key)
        if key == deal_reports.HIDDEN_KEY:
            started.set()
            release.wait(timeout=5)
            return ["https://example.com/a"]
        return []

    monkeypatch.setattr(deal_reports, "_load_list", slow_load)
    deal_reports._HIDDEN_CACHE.update(
        at=0.0, links={"https://example.com/old"}, loaded=True,
        refreshing=False, generation=0,
    )
    results = []
    first = threading.Thread(target=lambda: results.append(deal_reports.hidden_links()))
    first.start()
    assert started.wait(timeout=5)
    second_value = deal_reports.hidden_links()
    assert second_value == {"https://example.com/old"}
    release.set()
    first.join(timeout=5)
    assert results and results[0] == {"https://example.com/a"}
    assert calls.count(deal_reports.HIDDEN_KEY) == 1

    # deal_verify.load_checks likewise serves the previous snapshot to a
    # concurrent reader while one refresh is in flight.
    monkeypatch.setattr(deal_verify, "_CACHE", {
        "at": 0.0, "checks": {"old": {"checked_at": 1, "status": "ok"}},
        "refreshing": False, "generation": 0,
    })
    started.clear()
    release.clear()
    calls.clear()

    def slow_checks():
        calls.append("load")
        started.set()
        release.wait(timeout=5)
        return {"new": {"checked_at": 2, "status": "ok"}}

    monkeypatch.setattr(deal_verify, "_load", slow_checks)
    results = []
    first = threading.Thread(target=lambda: results.append(deal_verify.load_checks()))
    first.start()
    assert started.wait(timeout=5)
    assert set(deal_verify.load_checks()) == {"old"}
    release.set()
    first.join(timeout=5)
    assert results == [{"new": {"checked_at": 2, "status": "ok"}}]
    assert len(calls) == 1


# #128/#129/#130: cache normalization, variant prices/history and retained copies.
def test_cache_variant_prices_history_and_retained_metadata(tmp_path, monkeypatch):
    cleaned = cache._clean_cache({
        "gpus": [{"name": "GPU", "price": 100, "score": "bad"}],
        "cpus": [{"name": 123, "price": 50}],
    })
    assert cleaned["gpus"][0]["score"] is None
    assert cleaned["cpus"] == []

    prices = cache._price_map({"storage": [
        {"name": "ADATA Falcon", "capacity_gb": 512, "price": 57.99},
        {"name": "ADATA Falcon", "capacity_gb": 2000, "price": 209.99},
    ]})
    assert len(prices["storage"]) == 2
    assert sorted(prices["storage"].values()) == [57.99, 209.99]

    history_path = tmp_path / "price_history_us.json"
    monkeypatch.setattr(cache, "_history_path", lambda region="us": str(history_path))
    monkeypatch.setattr(cache, "_history_mem", {})
    snap = {"date": "2026-12-01", "ts": 1, "prices": {"storage": {
        cache._variant_key("storage", {"name": "ADATA Falcon", "capacity_gb": 512}): 50.0,
        cache._variant_key("storage", {"name": "ADATA Falcon", "capacity_gb": 2000}): 200.0,
    }}}
    history_path.write_text(json.dumps([snap]), encoding="utf-8")
    small = cache._variant_key("storage", {"name": "ADATA Falcon", "capacity_gb": 512})
    large = cache._variant_key("storage", {"name": "ADATA Falcon", "capacity_gb": 2000})
    assert cache.get_price_history("storage", "ADATA Falcon", "us", variant=small) == [{"ts": 1, "price": 50.0}]
    assert cache.get_price_history("storage", "ADATA Falcon", "us", variant=large) == [{"ts": 1, "price": 200.0}]

    old = {
        "cpus": [{"name": "Old CPU", "price": 100.0, "prev_price": 120.0,
                  "price_change_pct": -16.67}],
        "_saved_at": 1,
    }
    old_snapshot = copy.deepcopy(old)
    monkeypatch.setattr(cache, "load_cache", lambda region="us": old)
    monkeypatch.setattr(cache, "_fx_rate", lambda region: 1.0)
    monkeypatch.setattr(cache, "_load_history", lambda region="us": [])
    monkeypatch.setattr(cache, "_save_history", lambda history, region="us": None)
    monkeypatch.setattr(passmark, "scrape_cpus", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    monkeypatch.setattr(passmark, "scrape_gpus", lambda: [])
    from scrapers import pcpp
    monkeypatch.setattr(pcpp, "scrape_parts", lambda region="us": {})
    monkeypatch.setattr(pcpp, "scrape_cpu_cores", lambda region="us": [])
    monkeypatch.setattr(pcpp, "scrape_gpu_specs", lambda region="us": [])
    monkeypatch.setattr(prebuilt, "scrape_prebuilts", lambda: [])
    saved = {}
    monkeypatch.setattr(cache, "save_cache", lambda payload, region="us": saved.update(payload))
    cache._do_scrape("us")
    assert saved["cpus"][0]["prev_price"] == 120.0
    assert saved["cpus"][0]["price_change_pct"] == -16.67
    assert old == old_snapshot  # live cache object was not mutated


# #131/#148/#157: scraper failures refuse incomplete data and cap response bodies.
def test_scraper_and_http_limit_behaviour(monkeypatch):
    import http_limits

    class Response:
        status_code = 200
        headers = {"Content-Length": "999999"}

        def raise_for_status(self):
            return None

        def iter_content(self, size):
            yield b"x" * 100

        def close(self):
            pass

    with pytest.raises(ValueError):
        http_limits.read_bytes(Response(), max_bytes=1000)

    rss = (
        b"<rss><channel><item><title>HP Gaming Desktop original $999.99 now $799.99</title>"
        b"<link>https://slickdeals.net/f/123</link><description>Gaming desktop</description>"
        b"</item></channel></rss>"
    )

    class RssResponse:
        status_code = 200
        headers = {}
        content = rss

        def raise_for_status(self):
            return None

        def close(self):
            pass

    def fake_get(url, **kwargs):
        if "prebuilt+pc" in url:
            raise RuntimeError("blocked")
        return RssResponse()

    monkeypatch.setattr(prebuilt.requests, "get", fake_get)
    with pytest.raises(RuntimeError):
        prebuilt.scrape_prebuilts()


# #125: a slow image fetch cannot occupy every request handler slot.
def test_slow_image_proxy_does_not_starve_pages(monkeypatch):
    _clear_rate()
    started = threading.Event()
    release = threading.Event()

    def slow_photo(q, link=None):
        started.set()
        release.wait(timeout=5)
        return "https://m.media-amazon.com/images/I/x.jpg"

    monkeypatch.setattr(app_module, "find_photo", slow_photo)
    results = []

    def image_call():
        results.append(app_module.app.test_client().get(
            "/api/image?q=Slow+Part&cat=gpu",
        ))

    worker = threading.Thread(target=image_call)
    worker.start()
    assert started.wait(timeout=5)
    other = app_module.app.test_client().get("/api/image?q=Other+Part&cat=gpu")
    assert other.status_code == 302
    assert other.headers["Location"].endswith("/api/placeholder?cat=gpu")
    assert app_module.app.test_client().get("/").status_code == 200
    release.set()
    worker.join(timeout=5)
    assert results and results[0].status_code == 302


# #137: huge JSON integers return 4xx rather than 500.
def test_huge_json_integers_are_rejected(monkeypatch):
    _clear_rate()
    client = app.test_client()
    huge = 10 ** 400
    assert client.post("/api/vitals", json={"name": "LCP", "value": huge}).status_code == 204
    monkeypatch.setattr(app_module.newegg_quote, "enabled", lambda: True)
    response = client.post(
        "/api/newegg-quote", json={"budget": huge, "parts": {}},
    )
    assert response.status_code == 400
    monkeypatch.setattr(app_module.alert_store, "enabled", lambda: True)
    monkeypatch.setattr(app_module.alert_store, "subscribe", lambda *a, **k: (True, "ok"))
    response = client.post("/api/alerts", json={
        "email": "a@example.com", "cat": "cpu", "name": "CPU",
        "target": huge, "consent": True,
    })
    assert response.status_code == 400


# #138: latency and vitals summaries ignore stale samples.
def test_metrics_ignore_samples_outside_window(monkeypatch):
    now = app_module._time.time()
    monkeypatch.setattr(app_module, "_LATENCY_SAMPLES", app_module.deque([
        (now - app_module.LATENCY_WINDOW_SECONDS - 10, 9000.0),
        (now - 5, 100.0),
    ]))
    latency = app_module._latency_summary()
    assert latency["samples"] == 1
    assert latency["p95_ms"] == 100.0
    monkeypatch.setattr(app_module, "_VITALS", {
        "LCP": app_module.deque([
            (now - app_module.VITALS_WINDOW_SECONDS - 10, 9000.0, "old"),
            (now - 5, 2000.0, "new"),
        ]),
        "CLS": app_module.deque(), "FCP": app_module.deque(), "TTFB": app_module.deque(),
    })
    vitals = app_module._vitals_summary()
    assert vitals["LCP"]["samples"] == 1
    assert vitals["LCP"]["p75"] == 2000.0
    assert vitals["LCP"]["clients"] == 1


# #141/#178: push respects region/topics, idempotency and concurrent resubscribe.
def test_push_region_topics_idempotency_and_resubscribe(monkeypatch, tmp_path):
    calls = []

    class FakeWebPushException(Exception):
        pass

    fake = types.SimpleNamespace(
        WebPushException=FakeWebPushException,
        webpush=lambda **kwargs: calls.append(kwargs),
    )
    monkeypatch.setitem(sys.modules, "pywebpush", fake)
    monkeypatch.setattr(push, "enabled", lambda: True)
    store = [
        {"endpoint": "https://fcm.googleapis.com/fcm/send/uk",
         "keys": {"p256dh": "p" * 20, "auth": "a" * 20},
         "region": "uk", "topics": ["gpu"], "updated_at": 1},
        {"endpoint": "https://fcm.googleapis.com/fcm/send/de",
         "keys": {"p256dh": "p" * 20, "auth": "a" * 20},
         "region": "de", "topics": ["cpu"], "updated_at": 1},
    ]
    monkeypatch.setattr(push, "_load_strict", lambda: copy.deepcopy(store))
    def save(records):
        store[:] = copy.deepcopy(records)
        return True
    monkeypatch.setattr(push, "_save", save)
    monkeypatch.setattr(push, "_resolve_host", lambda host: ["142.250.1.1"])
    deals = [
        {"title": "US GPU Deal", "price": 499, "cat": "gpu"},
        {"title": "US CPU Deal", "price": 199, "cat": "cpu"},
    ]
    result = push.send(deals, "https://pc-parts-an-deals.foo")
    assert result["ok"] and result["sent"] == 2
    payloads = {json.loads(c["data"])["url"]: json.loads(c["data"]) for c in calls}
    assert "https://pc-parts-an-deals.foo/uk/category/gpu" in payloads
    assert "https://pc-parts-an-deals.foo/de/category/cpu" in payloads
    assert "GPU Deal" in payloads["https://pc-parts-an-deals.foo/uk/category/gpu"]["body"]
    assert "CPU Deal" in payloads["https://pc-parts-an-deals.foo/de/category/cpu"]["body"]
    calls.clear()
    # Retrying the same batch does not duplicate notifications.
    assert push.send(deals, "https://pc-parts-an-deals.foo")["sent"] == 0
    assert calls == []

    # A concurrent re-subscribe during a 410 removal must survive the merge.
    endpoint = "https://fcm.googleapis.com/fcm/send/a"
    old = {"endpoint": endpoint, "keys": {"p256dh": "old-p", "auth": "old-a"},
           "updated_at": 1}
    fresh = {"endpoint": endpoint, "keys": {"p256dh": "new-p", "auth": "new-a"},
             "updated_at": 2}
    snapshots = iter([[old], [fresh], [fresh]])
    saved = []
    monkeypatch.setattr(push, "_load_strict", lambda: copy.deepcopy(next(snapshots)))
    monkeypatch.setattr(push, "_save", lambda records: saved.append(records) or True)

    def gone(**kwargs):
        response = types.SimpleNamespace(status_code=410)
        raise FakeWebPushException(response)

    fake.webpush = gone
    result = push.send([{"title": "Deal", "price": 1, "cat": "gpu"}],
                       "https://example.test")
    assert result["ok"]
    assert saved and saved[0][0]["keys"]["auth"] == "new-a"


# #170: noindex price-history pages emit no hreflang links.
def test_noindex_price_history_omits_hreflang(monkeypatch):
    _clear_rate()
    monkeypatch.setattr(app_module, "get_price_history", lambda *a, **k: [])
    client = app.test_client()
    html = client.get("/price-history/gpu/intel-arc-b580").get_data(as_text=True)
    assert "noindex" in html
    assert 'hreflang="en-US"' not in html


# #171: alert manage shows the record's regional currency.
def test_alert_manage_regional_currency(monkeypatch):
    _clear_rate()
    record = {
        "token": "tok", "email": "a@example.com", "cat": "gpu",
        "name": "RTX 5070", "target": 500, "region": "uk",
        "slug": "rtx-5070", "confirmed": True,
    }
    monkeypatch.setattr(app_module.alert_store, "lookup", lambda token: record)
    html = app.test_client().get("/alerts/manage?token=tok").get_data(as_text=True)
    assert "Current target: £500" in html
    assert "Current target: $500" not in html
    assert '<span class="input-group-text">£</span>' in html


# #136: scrape workflow publishes/triggers even when one region fails.
def test_scrape_workflow_always_runs_publish_steps():
    import yaml
    workflow = yaml.safe_load(Path(".github/workflows/scrape.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["scrape"]["steps"]
    by_name = {step.get("name"): step for step in steps}
    assert by_name["Commit refreshed data"].get("if") == "always()"
    assert by_name["Trigger live scrape"].get("if") == "always()"


# #158: .env.example documents operator-facing knobs.
def test_env_example_documents_operator_variables():
    example = Path(".env.example").read_text(encoding="utf-8")
    for name in (
        "ORIGIN_URL", "EDGE_CACHE_HOST", "CLOUDFLARE_ACCOUNT_ID",
        "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ZONE_ID", "WAITRESS_THREADS",
        "REGIONS", "GO_LINK_SECRET_PREVIOUS", "SITE_BASE_URL", "PC_PARTS_LOG_DIR",
    ):
        assert name + "=" in example
