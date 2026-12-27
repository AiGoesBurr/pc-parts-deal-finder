import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import cache

cache.CACHE_TTL = 10 ** 9
from app import app
import app as app_module
import deal_health


def _extra_index():
    rows = {
        "storage": [
            {"name": "Samsung 990 Pro", "brand": "Samsung", "model": "990 Pro",
             "capacity_gb": 2000, "price": 189.99},
        ],
        "memory": [
            {"name": "Corsair Vengeance 32 GB", "brand": "Corsair",
             "model": "Vengeance 32 GB", "capacity_gb": 32,
             "module_type": "DDR5", "price": 119.99},
        ],
        "psu": [
            {"name": "Corsair RM850x", "brand": "Corsair", "model": "RM850x",
             "wattage": 850, "price": 129.99},
        ],
        "case": [
            {"name": "Corsair 4000D Airflow", "brand": "Corsair",
             "model": "4000D Airflow", "price": 79.99},
        ],
    }
    return app_module._build_extra_part_index(rows)


def test_deal_matches_storage_memory_psu_and_case():
    index = ({}, {}, _extra_index())
    cases = [
        ("Samsung 990 PRO 2TB NVMe SSD", "storage", "samsung-990-pro"),
        ("Corsair Vengeance 32GB DDR5-6000", "memory", "corsair-vengeance-32-gb"),
        ("Corsair Vengeance 32GB (2x16GB) DDR5-6000", "memory", "corsair-vengeance-32-gb"),
        ("Corsair RM850x 850W 80+ Gold PSU", "psu", "corsair-rm850x"),
        ("Corsair 4000D Airflow ATX Mid Tower Case", "case", "corsair-4000d-airflow"),
    ]
    for title, cat, slug in cases:
        match = app_module._match_deal_part({"title": title, "cat": cat}, index)
        assert match and match["cat"] == cat, title
        assert match["slug"] == slug, title
        assert match["confidence"] >= app_module.PART_MATCH_MIN_CONFIDENCE


def test_retailer_marketing_tails_do_not_block_matching():
    rows = {"storage": [{
        "name": "SAMSUNG SSD 9100 PRO 2TB, PCIe 5.0x4 M.2 2280, "
                "Seq. Read Speeds Up to 14,700MB/s, Gaming",
        "brand": "Samsung",
        "capacity_gb": 2000,
        "price": 349.99,
    }]}
    index = ({}, {}, app_module._build_extra_part_index(rows))
    title = ("Samsung SSD 9100 PRO 2TB, PCIe 5.0x4 M.2 2280, "
             "Up to 14,700MB/s | NVMe Internal Solid State")
    match = app_module._match_deal_part({"title": title, "cat": "storage"}, index)
    assert match and match["slug"].startswith("samsung-ssd-9100-pro-2tb")


def test_deal_matching_rejects_uncertain_specs():
    index = ({}, {}, _extra_index())
    rejected = [
        ("Samsung 990 PRO 4TB NVMe SSD", "storage"),
        ("Samsung 980 PRO 2TB NVMe SSD", "storage"),
        ("Corsair Vengeance 32GB DDR4-3200", "memory"),
        ("Corsair Vengeance 16GB DDR5-6000", "memory"),
        ("Corsair RM750x 750W PSU", "psu"),
        ("Corsair 750W PSU", "psu"),
        ("MSI GeForce RTX 5090 Gaming Desktop", "prebuilt"),
    ]
    for title, cat in rejected:
        assert app_module._match_deal_part(
            {"title": title, "cat": cat}, index
        ) is None, title


def test_implausible_original_prices_are_dropped():
    price, was_price, discount = app_module._healthy_prices(99.99, 129.99)
    assert price == 99.99 and was_price == 129.99
    assert round(discount, 1) == 23.1

    assert app_module._healthy_prices(99.99, 9999)[1] is None
    assert app_module._healthy_prices(99.99, 99.99)[1] is None
    assert app_module._healthy_prices(50, 90)[0] > 0


def _health_state(entries, checked_at=None):
    return {
        "loaded": True,
        "entries": entries,
        "summary": {},
        "checked_at": checked_at or time.time(),
        "running": False,
    }


def test_dead_deals_are_hidden_and_alive_links_are_stamped(monkeypatch):
    now = time.time()
    base = {
        "title": "Samsung 990 PRO 2TB SSD", "link": "https://shop.example.com/ssd",
        "price": 189.99, "was_price": 249.99, "cat": "storage",
        "pubDate": "2026-12-01T12:00:00+00:00", "source": "Test",
        "merchant": "Example", "desc": "", "image": None,
    }
    dead = {**base, "link": "https://shop.example.com/dead"}
    alive = {**base, "link": "https://shop.example.com/alive"}
    key_dead = deal_health.link_key(dead["link"])
    key_alive = deal_health.link_key(alive["link"])
    entries = {
        key_dead: {"link": dead["link"], "status": "dead", "checked_at": now},
        key_alive: {"link": alive["link"], "status": "alive", "checked_at": now,
                    "last_ok": now - 120},
    }
    monkeypatch.setattr(app_module, "_deal_health", _health_state(entries, now))
    monkeypatch.setattr(app_module, "_deals_cache", {
        "at": now, "data": [dead, alive], "loading": False,
        "sources": {}, "loaded": True,
    })
    result = app_module.fetch_deals()
    assert [d["link"] for d in result] == [alive["link"]]
    assert result[0]["last_verified"]


def test_deal_link_status_requires_a_token(monkeypatch):
    monkeypatch.delenv("DEAL_LINK_TOKEN", raising=False)
    monkeypatch.delenv("ALERT_CRON_TOKEN", raising=False)
    monkeypatch.setattr(app_module, "_deal_health", _health_state({}, time.time()))
    client = app.test_client()
    assert client.get("/api/deal-links/status").status_code == 403
    monkeypatch.setenv("DEAL_LINK_TOKEN", "link-secret")
    assert client.get("/api/deal-links/status").status_code == 403
    body = client.get(
        "/api/deal-links/status", headers={"X-Deal-Link-Token": "link-secret"}
    ).get_json()
    assert body["ok"] is True
    assert body["running"] is False


def test_link_checker_blocks_private_addresses(monkeypatch):
    calls = []
    monkeypatch.setattr(deal_health, "_public_url", lambda url: url.startswith("https://public."))
    monkeypatch.setattr(
        deal_health, "_pinned_get",
        lambda url, timeout: calls.append(url) or (200, None),
    )
    assert deal_health._check_one("http://127.0.0.1/", 1) == ("blocked", None)
    assert deal_health._check_one(r"http://127.0.0.1:8080\@public.example/", 1) == ("blocked", None)
    assert calls == []


def test_link_checker_blocks_redirects_to_private_addresses(monkeypatch):
    urls = []

    def fake_pinned(url, timeout):
        urls.append(url)
        return 302, "http://127.0.0.1/private"

    monkeypatch.setattr(
        deal_health, "_public_url", lambda url: url.startswith("https://public.")
    )
    monkeypatch.setattr(deal_health, "_pinned_get", fake_pinned)
    assert deal_health._check_one("https://public.example/start", 1) == ("blocked", None)
    assert urls == ["https://public.example/start"]


def test_pinned_get_connects_to_the_validated_ip_and_keeps_the_host(monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen["path"] = self.path
            seen["host"] = self.headers.get("Host")
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        monkeypatch.setattr(
            deal_health, "_resolve_public_ips", lambda host, value: ["127.0.0.1"]
        )
        status, location = deal_health._pinned_get(
            f"http://pinned.invalid:{port}/deal?x=1", 2
        )
        assert (status, location) == (200, None)
        assert seen["path"] == "/deal?x=1"
        assert seen["host"] == f"pinned.invalid:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_link_errors_must_be_consecutive(monkeypatch):
    responses = iter([
        ("error", None), ("blocked", 403), ("error", None),
        ("unknown", None), ("error", None),
    ])
    monkeypatch.setattr(deal_health, "_check_one", lambda *a: next(responses))
    entries = {}
    for step in range(5):
        entries, _ = deal_health.check_deals(
            [{"link": "https://example.com/deal"}],
            previous=entries,
            limit=1,
            now=1000 + step,
        )
    entry = entries[deal_health.link_key("https://example.com/deal")]
    assert entry["status"] != "dead"
    assert entry["errors"] == 1


def test_deal_health_check_classifies_statuses(monkeypatch):
    monkeypatch.setattr(
        deal_health, "_check_one",
        lambda url, timeout: (
            "dead", 404
        ) if "gone" in url else ("blocked", 403) if "blocked" in url else ("alive", 200),
    )
    entries, summary = deal_health.check_deals(
        [
            {"link": "https://example.com/gone"},
            {"link": "https://example.com/blocked"},
            {"link": "https://example.com/ok"},
        ],
        previous={},
        limit=10,
        now=1000,
    )
    assert entries[deal_health.link_key("https://example.com/gone")]["status"] == "dead"
    assert entries[deal_health.link_key("https://example.com/blocked")]["status"] == "blocked"
    assert entries[deal_health.link_key("https://example.com/ok")]["status"] == "alive"
    assert summary["checked"] == 3
    assert summary["counts"]["dead"] == 1


def test_health_degrades_when_deal_health_is_missing(monkeypatch):
    monkeypatch.setattr(app_module, "_deal_health", {
        "loaded": False, "entries": {}, "summary": {}, "checked_at": None,
        "running": False, "attempted_at": 0.0, "last_error": None,
    })
    monkeypatch.setattr(app_module.deal_health, "load", lambda path: None)
    client = app.test_client()
    response = client.get("/health")
    assert response.status_code == 503
    body = response.get_json()
    assert body["deal_links"]["stored"] == 0
    assert body["deal_links"]["error"] == "unreadable"


def test_deal_health_load_failure_is_not_cached(monkeypatch):
    state = {
        "loaded": False, "entries": {}, "summary": {}, "checked_at": None,
        "running": False, "attempted_at": 0.0, "last_error": None,
    }
    monkeypatch.setattr(app_module, "_deal_health", state)
    calls = []
    monkeypatch.setattr(
        app_module.deal_health, "load", lambda path: calls.append(path) or None
    )
    app_module._ensure_deal_health_loaded()
    assert state["loaded"] is False
    assert state["last_error"] == "unreadable"
    app_module._ensure_deal_health_loaded()
    assert len(calls) == 1


def test_version_reads_git_when_commit_env_is_unknown(monkeypatch):
    monkeypatch.setenv("GIT_COMMIT", "unknown")
    monkeypatch.delenv("RENDER_GIT_COMMIT", raising=False)
    monkeypatch.delenv("SOURCE_VERSION", raising=False)
    version = app.test_client().get("/version").get_json()
    assert version["commit"] != "unknown"


def test_git_commit_resolution_supports_linked_worktrees(tmp_path):
    root = tmp_path / "wt"
    root.mkdir()
    common = tmp_path / "main-git"
    (common / "refs" / "heads").mkdir(parents=True)
    (common / "refs" / "heads" / "main").write_text(
        "abcdef1234567890abcdef1234567890abcdef12\n", encoding="utf-8"
    )
    (common / "packed-refs").write_text(
        "# pack-refs\nfedcba9876543210fedcba9876543210fedcba98 refs/heads/packed\n",  # pragma: allowlist secret
        encoding="utf-8",
    )
    worktree_git = common / "worktrees" / "wt"
    worktree_git.mkdir(parents=True)
    (worktree_git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (worktree_git / "commondir").write_text("../..\n", encoding="utf-8")
    (root / ".git").write_text(f"gitdir: {worktree_git}\n", encoding="utf-8")
    assert app_module._git_commit_from_files(str(root)) == "abcdef123456"  # pragma: allowlist secret
    (worktree_git / "HEAD").write_text("ref: refs/heads/packed\n", encoding="utf-8")
    assert app_module._git_commit_from_files(str(root)) == "fedcba987654"  # pragma: allowlist secret


def test_health_cache_freshness_uses_24_hour_threshold(monkeypatch):
    now = time.time()
    old = now - 25 * 3600
    monkeypatch.setattr(
        app_module, "cache_metadata",
        lambda region="us": {
            "available": True, "saved_at": old,
            "saved_at_iso": "old", "counts": {"cpus": 1},
        },
    )
    monkeypatch.setattr(app_module, "_deal_health", {
        "loaded": True,
        "entries": {"x": {"status": "alive"}},
        "summary": {}, "checked_at": now, "running": False,
        "attempted_at": now, "last_error": None,
    })
    response = app.test_client().get("/health")
    assert response.status_code == 503
    body = response.get_json()
    assert body["status"] == "degraded"
    assert body["cache"]["max_age_hours"] == 24
    assert body["region_status"]["us"]["fresh"] is False
    assert body["cache"]["age_hours"] == 25.0


def test_status_uses_the_same_24_hour_cache_threshold_as_health(monkeypatch):
    now = time.time()
    old = now - 48 * 3600
    monkeypatch.setattr(
        app_module, "cache_metadata",
        lambda region="us": {
            "available": True, "saved_at": old,
            "saved_at_iso": "old", "counts": {"cpus": 1},
        },
    )
    monkeypatch.setattr(
        app_module, "get_data",
        lambda region="us": {"_saved_at": old, "cpus": [{"name": "CPU"}]},
    )
    monkeypatch.setattr(app_module, "_deals_cache", {
        "at": now,
        "data": [{"title": "Deal", "link": "https://example.com/deal",
                  "price": 10}],
        "loading": False, "sources": {}, "loaded": True,
    })
    monkeypatch.setattr(app_module, "_deal_health", {
        "loaded": True,
        "entries": {"x": {"status": "alive"}},
        "summary": {}, "checked_at": now, "running": False,
        "attempted_at": now, "last_error": None,
    })
    client = app.test_client()
    status_html = client.get("/status").get_data(as_text=True)
    assert "Degraded" in status_html
    assert "Needs attention" in status_html
    assert client.get("/health").status_code == 503


def test_version_and_vitals_endpoints(monkeypatch):
    client = app.test_client()
    version = client.get("/version").get_json()
    assert version["version"]
    assert "commit" in version and "uptime_seconds" in version

    monkeypatch.setenv("RUM_TOKEN", "rum-secret")
    app_module._VITALS["LCP"].clear()
    assert client.post("/api/vitals", json={"name": "LCP", "value": 2100}).status_code == 204
    assert client.post("/api/vitals", json={"name": "LCP", "value": 4100}).status_code == 204
    assert client.get("/api/vitals-summary").status_code == 403
    summary = client.get(
        "/api/vitals-summary", headers={"X-RUM-Token": "rum-secret"}
    ).get_json()
    assert summary["vitals"]["LCP"]["samples"] == 2
    assert summary["vitals"]["LCP"]["p75"] == 4100
    assert summary["vitals"]["LCP"]["clients"] == 1
    assert "p95_ms" in summary["latency"]

    app_module._VITALS["LCP"].clear()
    assert client.post(
        "/api/vitals", json={"name": "LCP", "value": 5000},
        headers={"CF-Connecting-IP": "1.1.1.1", "CF-Ray": "test-1"},
    ).status_code == 204
    assert client.post(
        "/api/vitals", json={"name": "LCP", "value": 6000},
        headers={"CF-Connecting-IP": "2.2.2.2", "CF-Ray": "test-2"},
    ).status_code == 204
    summary = client.get(
        "/api/vitals-summary", headers={"X-RUM-Token": "rum-secret"}
    ).get_json()
    assert summary["vitals"]["LCP"]["clients"] == 2

    response = client.get("/about")
    assert response.headers.get("Server-Timing", "").startswith("app;dur=")
