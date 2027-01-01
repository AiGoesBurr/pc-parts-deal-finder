import copy
import json
import re
import sys
import types
from pathlib import Path

import pytest

import alerts
import app as app_module
import cache
import deal_health
import newsletter
import push
import retailer_api
from app import app
from deal_text import parse_price
from scripts import (
    check_deploy,
    dast_smoke,
    deploy_edge_cache_worker,
    reverse_api_discover,
)


def _clear_rate():
    app_module._RATE_BUCKETS.clear()


def test_parse_price_gift_card_orderings():
    assert parse_price("HP Gaming Desktop with $100 Gift Card, Now $799.99") == 799.99
    assert parse_price("HP Gaming Desktop with $100 eGift Card, Now $799.99") == 799.99
    assert parse_price("HP Gaming Desktop $799.99 + $100 Gift Card") == 799.99
    assert parse_price("Corsair RM850x PSU + $50 gift card") is None


def test_dast_challenge_fails_instead_of_skipping(monkeypatch):
    class ChallengeSession:
        headers = {}

        def get(self, *args, **kwargs):
            return types.SimpleNamespace(
                status_code=403,
                headers={"Cf-Mitigated": "challenge"},
            )

    monkeypatch.setattr(dast_smoke.requests, "Session", ChallengeSession)
    monkeypatch.setattr(sys, "argv", ["dast_smoke.py"])
    assert dast_smoke.main() == 1


def test_cron_endpoints_return_503_when_all_sends_fail(monkeypatch):
    _clear_rate()
    monkeypatch.setenv("ALERT_CRON_TOKEN", "cron-secret")
    monkeypatch.setenv("SITE_URL", "https://example.com")
    import alerts as alert_module
    monkeypatch.setattr(alert_module, "BASE_URL", "https://example.com")
    monkeypatch.setattr(alert_module, "enabled", lambda: True)
    monkeypatch.setattr(alert_module, "digest", lambda *a, **k: {"sent": 0, "failed": 1})
    monkeypatch.setattr(alert_module, "run", lambda *a, **k: {"sent": 0, "failed": 1})
    monkeypatch.setattr(newsletter, "enabled", lambda: True)
    monkeypatch.setattr(
        newsletter, "send_weekly",
        lambda deals, base: {"sent": 0, "failed": 1, "subscribers": 1},
    )
    monkeypatch.setattr(push, "enabled", lambda: True)
    monkeypatch.setattr(
        push, "send",
        lambda deals, base: {"ok": True, "sent": 0, "failed": 1, "removed": 0},
    )
    client = app.test_client()
    headers = {"X-Alert-Token": "cron-secret"}
    for path in (
        "/api/alerts/digest", "/api/alerts/run",
        "/api/newsletter/digest", "/api/push/send",
    ):
        response = client.post(path, headers=headers)
        assert response.status_code == 503, path
        assert response.get_json()["ok"] is False, path


def test_edge_worker_deploy_exits_nonzero_on_failed_upload(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["deploy_edge_cache_worker.py"])
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "x")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "a")
    monkeypatch.setenv("CLOUDFLARE_ZONE_ID", "z")
    monkeypatch.setenv("EDGE_CACHE_HOST", "example.test")
    monkeypatch.setattr(
        deploy_edge_cache_worker, "upload",
        lambda token, account: {"success": False, "errors": [{"message": "no"}]},
    )
    assert deploy_edge_cache_worker.main() == 1


def test_push_transient_failure_can_be_retried(monkeypatch, tmp_path):
    class FakeWebPushException(Exception):
        def __init__(self, response=None):
            self.response = response

    calls = []
    state = {"fail": True}

    def fake_webpush(**kwargs):
        calls.append(kwargs)
        if state["fail"]:
            state["fail"] = False
            raise FakeWebPushException(types.SimpleNamespace(status_code=500))

    fake = types.SimpleNamespace(
        WebPushException=FakeWebPushException, webpush=fake_webpush,
    )
    monkeypatch.setitem(sys.modules, "pywebpush", fake)
    monkeypatch.setattr(push, "enabled", lambda: True)
    monkeypatch.setattr(push, "_resolve_host", lambda host: ["142.250.1.1"])
    store = [{
        "endpoint": "https://fcm.googleapis.com/fcm/send/test",
        "keys": {"p256dh": "p" * 20, "auth": "a" * 20},
        "updated_at": 1,
    }]
    monkeypatch.setattr(push, "_load_strict", lambda: copy.deepcopy(store))

    def save(records):
        store[:] = copy.deepcopy(records)
        return True

    monkeypatch.setattr(push, "_save", save)
    deals = [{"title": "Deal", "price": 1, "cat": "gpu"}]
    first = push.send(deals, "https://example.test")
    assert first["failed"] == 1 and first["sent"] == 0
    second = push.send(deals, "https://example.test")
    assert second["sent"] == 1 and second["failed"] == 0
    assert len(calls) == 2


def test_alert_daily_cap_counts_repeated_same_record(tmp_path, monkeypatch):
    monkeypatch.setattr(alerts, "STORE_FILE", str(tmp_path / "alerts.json"))
    monkeypatch.setattr(alerts.upstash, "configured", lambda: False)
    monkeypatch.setattr(alerts, "RESEND_KEY", "key")
    monkeypatch.setattr(alerts, "FROM_EMAIL", "a@example.com")
    monkeypatch.setattr(alerts, "BASE_URL", "https://example.com")
    monkeypatch.setenv("ALERTS_ENABLED", "1")
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setattr(alerts, "EMAIL_CONFIRMATION_COOLDOWN", 0)
    monkeypatch.setattr(alerts, "EMAIL_CONFIRMATIONS_PER_DAY", 2)
    clock = [1_000_000.0]
    monkeypatch.setattr(alerts.time, "time", lambda: clock[0])
    sent = []
    monkeypatch.setattr(
        alerts, "_send_confirmation",
        lambda record, base: (sent.append(record["token"]), (True, ""))[1],
    )
    for index in range(3):
        alerts.subscribe(
            "a@example.com", "gpu", "RTX 5070", 500 + index, "us",
            "rtx-5070", "https://example.com",
        )
        clock[0] += 300
    assert len(sent) == 2


def test_isolated_quote_semaphore_slot():
    assert app_module._QUOTE_SLOTS is not app_module._BATCH_JOB_SLOTS
    assert app_module._QUOTE_SLOTS.acquire(blocking=False)
    assert app_module._BATCH_JOB_SLOTS.acquire(blocking=False)
    app_module._QUOTE_SLOTS.release()
    app_module._BATCH_JOB_SLOTS.release()


def test_retailer_feed_rejects_oversized_response(monkeypatch):
    closed = []

    class Huge:
        headers = {
            "Content-Type": "application/json",
            "Content-Length": str(retailer_api.http_limits.DEFAULT_MAX_BYTES + 1),
        }

        def raise_for_status(self):
            return None

        def close(self):
            closed.append(True)

    monkeypatch.setattr(retailer_api.requests, "get", lambda *a, **k: Huge())
    items, error, _duration = retailer_api._fetch_feed("X", "https://example.test/feed.json")
    assert items == [] and error
    assert closed


def test_reverse_api_discover_blocks_repo_output_and_filters_env(tmp_path, monkeypatch):
    with pytest.raises(SystemExit) as exc:
        reverse_api_discover.main([
            "techpowerup", "--print-command", "--output-dir", ".",
        ])
    assert exc.value.code == 2
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    monkeypatch.setenv("OPENAI_API_KEY", "model-key")
    env = reverse_api_discover._tool_env()
    assert "GITHUB_TOKEN" not in env
    assert env.get("OPENAI_API_KEY") == "model-key"
    assert reverse_api_discover.main([
        "techpowerup", "--print-command", "--output-dir", str(tmp_path),
    ]) == 0


def test_forged_cf_ray_from_untrusted_peer_cannot_bypass_limits():
    _clear_rate()
    client = app.test_client()
    statuses = []
    for i in range(25):
        statuses.append(client.get(
            "/api/autobuild?budget=1000",
            headers={"CF-Ray": "forged", "CF-Connecting-IP": f"203.0.113.{i}"},
            environ_base={"REMOTE_ADDR": "192.0.2.7"},
        ).status_code)
    assert 429 in statuses
    _clear_rate()


def test_stale_gpu_override_and_removed_override_cleanup():
    payload = {
        "cpus": [{
            "name": "AMD Ryzen 7 9800X3D", "price": 444.0, "mark": 36000,
            "price_source": "Newegg",
            "price_link": "https://example.com/old",
            "price_updated": "2027-01-01T10:00:00+00:00",
        }],
        "gpus": [{
            "name": "Intel Arc B580", "price": 300.0, "score": 20000,
            "price_updated": "2027-01-01T10:00:00+00:00",
        }],
    }
    cache._apply_price_overrides(payload, {
        "cpu_prices": [],
        "pcpp_gpu_prices": [{
            "key": "arcb580", "vram_gb": 12, "price": 249.0,
            "source": "PCPartPicker", "updated": "2026-11-28T22:45:11+00:00",
        }],
    })
    assert payload["cpus"][0]["price"] is None
    assert "price_source" not in payload["cpus"][0]
    assert payload["gpus"][0]["price"] == 300.0
    assert "price_source" not in payload["gpus"][0]


def test_hreflang_keeps_compare_query_and_indexable_history(monkeypatch):
    _clear_rate()
    client = app.test_client()
    html = client.get("/uk/compare?cat=gpu").get_data(as_text=True)
    assert re.search(
        r'<link rel="alternate" hreflang="en-US" href="[^"]*/compare\?cat=gpu">',
        html,
    )
    monkeypatch.setattr(
        app_module, "get_price_history",
        lambda *a, **k: [{"ts": 1, "price": 100}, {"ts": 2, "price": 90}],
    )
    html = client.get("/price-history/gpu/intel-arc-b580").get_data(as_text=True)
    assert 'hreflang="en-US"' in html
    assert "noindex" not in html


def test_deal_health_previous_entries_are_preserved_and_cleaned(monkeypatch):
    monkeypatch.setattr(
        deal_health, "_check_one", lambda url, timeout: ("alive", 200),
    )
    deals = [{"link": "https://example.com/0"}]
    previous = {
        "example.com/0": {"link": "https://example.com/0", "status": "alive",
                          "checked_at": 100, "errors": 2},
        "bad": "not-a-dict",
    }
    entries, summary = deal_health.check_deals(
        deals, previous=previous, limit=1, now=1000,
    )
    assert summary["checked"] == 1
    assert entries["example.com/0"]["checked_at"] == 1000
    assert "bad" not in entries


def test_check_deploy_allows_data_only_drift(tmp_path):
    import subprocess

    def git(*args):
        subprocess.check_call(["git", "-C", str(tmp_path), *args],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    git("init")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (tmp_path / "app.py").write_text("x=1\n", encoding="utf-8")
    git("add", "app.py")
    git("commit", "-m", "code")
    running = subprocess.check_output(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True
    ).strip()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "cache.json").write_text("{}", encoding="utf-8")
    git("add", "data/cache.json")
    git("commit", "-m", "data")
    head = subprocess.check_output(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True
    ).strip()
    assert check_deploy._only_data_changed_since(str(tmp_path), running, head)
    (tmp_path / "app.py").write_text("x=2\n", encoding="utf-8")
    git("add", "app.py")
    git("commit", "-m", "code2")
    head2 = subprocess.check_output(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True
    ).strip()
    assert not check_deploy._only_data_changed_since(str(tmp_path), running, head2)


def test_frontend_and_ops_regression_markers():
    root = Path(__file__).resolve().parent.parent
    read = lambda rel: (root / rel).read_text(encoding="utf-8")
    assert "normSocket" in read("templates/compat.html")
    assert 'url.searchParams.delete("budget")' in read("templates/build.html")
    assert "sharedParams" in read("templates/build.html")
    assert "SHELL_CACHE" in read("static/sw.js")
    assert "clearChart()" in read("templates/category.html")
    assert "accountPushRegion" in read("templates/base.html")
    assert "await window.accountPush(true)" in read("templates/watchlist.html")
    assert "account:ready" in read("templates/savedbuilds.html")
    assert 'account:ready", () => paint()' in read("templates/part.html")
    assert "mkdir" in read("scripts/run_local_origin.cmd")
    active_pins = [
        line for line in read("pcpartpicker-no-deps.txt").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert not any(line.startswith("aiohttp==") for line in active_pins)
    assert "PyYAML==6.0.5" in read("requirements-dev.txt")
    assert "SNYK-PYTHON-PYYAML" not in read(".snyk")
    assert ".rae-runs/" in read(".gitignore") and "*.har" in read(".gitignore")
    assert "requirements-dev.txt" in read(".github/workflows/security.yml").split("pip-audit", 1)[1]
    scrape = read(".github/workflows/scrape.yml")
    assert "git rebase origin/main" in scrape
    assert "git push origin HEAD:main" in scrape
    health = read(".github/workflows/site-health.yml")
    assert "check_deploy.py" in health and "--allow-data-only" in health
    assert "raise SystemExit(1)" in health
