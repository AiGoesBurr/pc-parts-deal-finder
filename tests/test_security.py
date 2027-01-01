import re
from collections import deque
from pathlib import Path

import app as app_module
from app import app


def test_security_headers_on_pages_and_api():
    client = app.test_client()
    for path in ("/", "/deals", "/api/data/cpu"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Frame-Options"] == "DENY"
        assert "strict-origin-when-cross-origin" in response.headers["Referrer-Policy"]
        assert "camera=()" in response.headers["Permissions-Policy"]
        assert "max-age=31536000" in response.headers["Strict-Transport-Security"]
        csp = response.headers["Content-Security-Policy"]
        assert "default-src 'none'" in csp
        assert "https://www.googletagmanager.com" in csp
        assert "https://*.google-analytics.com" in csp
        assert "frame-ancestors 'none'" in csp
        assert "report-uri /api/csp-report" in csp
        assert "style-src-attr 'unsafe-inline'" in csp
        assert "manifest-src 'self'" in csp
        assert "worker-src 'self'" in csp
        assert response.headers["Cross-Origin-Opener-Policy"] == "same-origin-allow-popups"
        assert response.headers["Cross-Origin-Resource-Policy"] in ("same-origin", "cross-origin")
        for directive in csp.split("; "):
            name, _, value = directive.partition(" ")
            if name in ("script-src", "script-src-elem", "style-src", "style-src-elem"):
                assert "unsafe-inline" not in value, (name, value)
        nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
        if response.content_type.startswith("text/html"):
            assert f'nonce="{nonce}"' in response.get_data(as_text=True)
        script_elem = re.search(r"script-src-elem ([^;]+)", csp).group(1)
        assert "unsafe-inline" not in script_elem
        assert "'nonce-" in script_elem


def test_google_tag_manager_is_loaded_once_on_every_page():
    client = app.test_client()
    for path in (
        "/", "/deals", "/category/cpu", "/build", "/compare?cat=cpu",
        "/watchlist", "/part/cpu/amd-ryzen-7-9800x3d",
    ):
        html = client.get(path).get_data(as_text=True)
        assert html.count("GTM-56GPPMV3") == 1, path
        assert html.index("<head>") < html.index("GTM-56GPPMV3"), path
        assert "googletagmanager.com/gtm.js?id=GTM-56GPPMV3" in html, path
        assert "gtag('js', new Date());" in html, path


def test_every_inline_script_and_style_has_a_nonce():
    from bs4 import BeautifulSoup
    client = app.test_client()
    for path in (
        "/", "/deals", "/category/cpu", "/build", "/compare?cat=cpu",
        "/watchlist", "/part/cpu/amd-ryzen-7-9800x3d",
    ):
        soup = BeautifulSoup(client.get(path).get_data(as_text=True), "html.parser")
        for tag in soup.find_all(["script", "style"]):
            if tag.get("src"):
                continue
            assert tag.get("nonce"), (path, str(tag)[:120])


def test_csp_report_endpoint_accepts_reports():
    response = app.test_client().post(
        "/api/csp-report",
        json={"csp-report": {"blocked-uri": "https://example.com/x.js"}},
        content_type="application/csp-report",
    )
    assert response.status_code == 204


def test_csp_reports_are_summarised(monkeypatch):
    monkeypatch.setenv("CSP_REPORT_TOKEN", "csp-secret")
    app_module._CSP_REPORTS.clear()
    app_module._CSP_STATS.update(count=0, last=None)
    client = app.test_client()
    response = client.post(
        "/api/csp-report",
        json={"csp-report": {
            "violated-directive": "script-src-elem",
            "blocked-uri": "https://example.com/x.js",
            "document-uri": "https://example.com/",
        }},
        content_type="application/csp-report",
    )
    assert response.status_code == 204
    denied = client.get("/api/csp-summary", headers={"X-CSP-Token": "wrong"})
    assert denied.status_code == 403
    assert client.get(
        "/api/csp-summary?token=csp-secret"
    ).status_code == 403
    summary = client.get(
        "/api/csp-summary", headers={"X-CSP-Token": "csp-secret"}
    ).get_json()
    assert summary["reports_1h"] == 1
    assert summary["recent"][0]["directive"] == "script-src-elem"
    health = client.get("/health").get_json()
    assert health["csp"]["reports_1h"] == 1


def test_csp_reports_strip_queries_and_control_characters(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.WARNING, logger="pcparts.app")
    monkeypatch.setenv("CSP_REPORT_TOKEN", "csp-secret")
    app_module._CSP_REPORTS.clear()
    app_module._CSP_STATS.update(count=0, last=None)
    client = app.test_client()
    response = client.post(
        "/api/csp-report",
        json={"csp-report": {
            "violated-directive": "script-src\r\nFAKE",
            "blocked-uri": "https://cdn.example/x.js?secret=1",
            "document-uri": "https://example.com/part?token=abc&x=1",
        }},
        content_type="application/csp-report",
    )
    assert response.status_code == 204
    summary = client.get(
        "/api/csp-summary", headers={"X-CSP-Token": "csp-secret"}
    ).get_json()
    report = summary["recent"][0]
    assert report["document"] == "https://example.com/part"
    assert report["blocked"] == "https://cdn.example/x.js"
    assert "\r" not in report["directive"] and "\n" not in report["directive"]
    assert "token=abc" not in caplog.text
    assert "secret=1" not in caplog.text
    assert "\r" not in caplog.text
    assert "script-src FAKE" in caplog.text


def test_csp_reports_strip_queries_from_relative_and_protocol_relative_uris(
        monkeypatch, caplog):
    import logging
    caplog.set_level(logging.WARNING, logger="pcparts.app")
    monkeypatch.setenv("CSP_REPORT_TOKEN", "csp-secret")
    app_module._RATE_BUCKETS.clear()
    app_module._CSP_REPORTS.clear()
    app_module._CSP_STATS.update(count=0, last=None)
    client = app.test_client()
    for blocked, document in (
        ("/account/verify?token=relative-secret", "//evil.example/x?token=proto-secret"),
        ("./reset?token=dot-secret", "inline"),
    ):
        response = client.post(
            "/api/csp-report",
            json={"csp-report": {
                "violated-directive": "script-src-elem",
                "blocked-uri": blocked,
                "document-uri": document,
            }},
            content_type="application/csp-report",
        )
        assert response.status_code == 204
    summary = client.get(
        "/api/csp-summary", headers={"X-CSP-Token": "csp-secret"}
    ).get_json()
    recent = summary["recent"]
    assert recent[0]["blocked"] == "/account/verify"
    assert recent[0]["document"] == "//evil.example/x"
    assert recent[1]["blocked"] == "./reset"
    assert recent[1]["document"] == "inline"
    assert "relative-secret" not in caplog.text
    assert "proto-secret" not in caplog.text
    assert "dot-secret" not in caplog.text
    assert app_module._clean_report_uri("self") == "self"
    assert app_module._clean_report_uri("eval") == "eval"


def test_static_assets_are_cacheable_but_service_worker_is_not():
    client = app.test_client()
    icon = client.get("/static/icons/icon-192.png")
    assert icon.status_code == 200
    assert "max-age=31536000" in icon.headers["Cache-Control"]
    thumb_path = next(Path("static/img/parts/thumbs/480").glob("*.webp"))
    thumb = client.get("/" + thumb_path.as_posix())
    assert thumb.status_code == 200
    assert thumb.headers["Content-Type"] == "image/webp"
    assert "max-age=31536000" in thumb.headers["Cache-Control"]
    worker = client.get("/sw.js")
    assert worker.status_code == 200
    assert "max-age=31536000" not in worker.headers["Cache-Control"]
    assert "no-cache" in worker.headers["Cache-Control"]
    page = client.get("/").get_data(as_text=True)
    assert "pcparts-static-v8" not in page
    assert "caches.keys()" not in page
    manifest = client.get("/static/manifest.json")
    assert manifest.status_code == 200
    manifest_cache = manifest.headers.get("Cache-Control", "")
    assert "max-age=300" in manifest_cache
    sw_text = Path("static/sw.js").read_text(encoding="utf-8")
    assert "caches.keys()" in sw_text
    assert 'fetch(req, {cache: "no-cache"})' in sw_text


def test_service_worker_does_not_intercept_api_requests():
    sw = Path("static/sw.js").read_text(encoding="utf-8")
    marker = 'url.pathname.startsWith("/api/")'
    start = sw.index(marker)
    statement = sw[start:sw.index(";", start)]
    assert "return" in statement
    assert "respondWith" not in statement


def test_csv_export_neutralises_formulas(monkeypatch):
    monkeypatch.setattr(app_module, "_rows", lambda cat: [
        {"name": "=cmd|' /C calc'!A0", "price": 1},
    ])
    response = app.test_client().get("/export/cpu.csv")
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert "'=cmd|' /C calc'!A0" in text
    assert not re.search(r"(^|,)=cmd", text)


def test_prebuilt_rows_drop_non_http_links(monkeypatch):
    monkeypatch.setattr(app_module, "get_data", lambda region="us": {
        "prebuilts": [
            {"name": "Bad", "link": "javascript:alert(1)",
             "source_url": "data:text/html,<script>alert(1)</script>"},
            {"name": "Good", "link": "https://example.com/deal",
             "source_url": "https://example.com/deal"},
        ],
    })
    rows = app_module._rows("prebuilt")
    assert rows[0]["link"] == ""
    assert rows[0]["source_url"] == ""
    assert rows[1]["link"] == "https://example.com/deal"


def test_expensive_public_routes_are_rate_limited():
    client = app.test_client()
    routes = [
        ("/api/og/site.png", "api_og", 120),
        ("/export/cpu.csv", "export_csv", 30),
        ("/alerts/confirm?token=missing", "alerts_confirm", 60),
        ("/alerts/unsubscribe?token=missing", "alerts_unsubscribe", 60),
    ]
    for path, key, limit in routes:
        app_module._RATE_BUCKETS.clear()
        app_module._RATE_BUCKETS[(key, "127.0.0.1")] = deque(
            [app_module._time.monotonic()] * limit
        )
        response = client.get(path)
        assert response.status_code == 429, path
        assert response.headers["Retry-After"]
    app_module._RATE_BUCKETS.clear()


def test_live_newegg_quote_is_rate_limited(monkeypatch):
    monkeypatch.setattr(app_module.newegg_quote, "enabled", lambda: True)
    client = app.test_client()
    app_module._RATE_BUCKETS.clear()
    app_module._RATE_BUCKETS[("api_newegg_quote", "127.0.0.1")] = deque(
        [app_module._time.monotonic()] * 8
    )
    response = client.post("/api/newegg-quote", json={
        "budget": 1000,
        "parts": {"cpu": {"name": "Test CPU"}},
    })
    assert response.status_code == 429
    assert response.headers["Retry-After"]
    app_module._RATE_BUCKETS.clear()


def test_scrape_endpoint_requires_constant_time_token(monkeypatch):
    monkeypatch.setenv("SCRAPE_TOKEN", "secret-token")
    monkeypatch.setattr(app_module, "get_data", lambda **kwargs: None)
    client = app.test_client()
    assert client.post("/api/scrape").status_code == 403
    assert client.post("/api/scrape", headers={"X-Scrape-Token": "wrong"}).status_code == 403
    assert client.post(
        "/api/scrape", headers={"X-Scrape-Token": "secret-token"}
    ).status_code == 200


def test_token_pages_omit_google_tag_manager():
    client = app.test_client()
    for path in (
        "/account/verify?token=secret",
        "/alerts/confirm?token=secret",
        "/alerts/unsubscribe?token=secret",
        "/newsletter/confirm?token=secret",
        "/newsletter/unsubscribe?token=secret",
    ):
        response = client.get(path)
        html = response.get_data(as_text=True)
        assert "GTM-56GPPMV3" not in html, path
        assert "googletagmanager.com/gtm.js" not in html, path


def test_consent_banner_initializes_after_dom_ready():
    html = app.test_client().get("/").get_data(as_text=True)
    assert "initConsentAndControls" in html
    assert "DOMContentLoaded" in html
    assert "window.GTM_URL" in html
    assert "loadConsentedTrackers" in html
