import re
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
        csp = response.headers["Content-Security-Policy-Report-Only"]
        assert "default-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp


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


def test_scrape_endpoint_requires_constant_time_token(monkeypatch):
    monkeypatch.setenv("SCRAPE_TOKEN", "secret-token")
    monkeypatch.setattr(app_module, "get_data", lambda **kwargs: None)
    client = app.test_client()
    assert client.post("/api/scrape").status_code == 403
    assert client.post("/api/scrape", headers={"X-Scrape-Token": "wrong"}).status_code == 403
    assert client.post(
        "/api/scrape", headers={"X-Scrape-Token": "secret-token"}
    ).status_code == 200
