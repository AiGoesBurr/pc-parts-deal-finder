import app as app_module
from app import app


def test_public_routes_contract():
    client = app.test_client()
    expected = {
        "/": 200,
        "/deals": 200,
        "/build": 200,
        "/compat": 200,
        "/compare?cat=gpu": 200,
        "/watchlist": 200,
        "/savedbuilds": 200,
        "/buildtemplates": 200,
        "/leaderboard": 200,
        "/install": 200,
        "/sources": 200,
        "/methodology": 200,
        "/about": 200,
        "/contact": 200,
        "/guide/best-budget-gaming-pc": 200,
        "/search?q=ryzen": 200,
        "/api/status": 200,
        "/api/history?cat=cpu&name=AMD%20Ryzen%207%209800X3D": 200,
        "/api/liveprice?q=rtx%205070": 410,
        "/api/placeholder?cat=cpu": 200,
        "/api/autobuild?budget=1000": 200,
        "/sitemap.xml": 200,
        "/sitemap-core.xml": 200,
        "/sitemap-parts.xml": 302,
        "/sitemap-parts-1.xml": 200,
        "/robots.txt": 200,
        "/sw.js": 200,
    }
    for path, status in expected.items():
        response = client.get(path)
        assert response.status_code == status, (path, response.status_code)


def test_404_json_for_api_and_html_for_pages():
    client = app.test_client()
    api = client.get("/api/not-a-route")
    assert api.status_code == 404
    assert api.is_json
    page = client.get("/not-a-route")
    assert page.status_code == 404
    assert "text/html" in page.content_type


def test_part_short_route_redirects_or_chooses():
    client = app.test_client()
    rows = app_module._rows("cpu")
    slug = app_module.part_slug(rows[0]["name"])
    response = client.get(f"/part/{slug}")
    assert response.status_code in (200, 301)


def test_part_page_renders_responsive_srcset(monkeypatch):
    rows = app_module._rows("cpu")
    slug = app_module.part_slug(rows[0]["name"])
    monkeypatch.setattr(app_module, "verified_image_info", lambda name: {
        "src": "/static/img/parts/thumbs/480/x.webp",
        "srcset": ("/static/img/parts/thumbs/240/x.webp 240w, "
                   "/static/img/parts/thumbs/480/x.webp 480w"),
    })
    html = app.test_client().get(f"/part/cpu/{slug}").get_data(as_text=True)
    assert "srcset=" in html
    assert "240w" in html


def test_export_unknown_category_returns_404():
    assert app.test_client().get("/export/nope.csv").status_code == 404


def test_image_endpoint_without_query_is_empty(monkeypatch):
    monkeypatch.setattr(app_module, "find_photo", lambda *args, **kwargs: None)
    response = app.test_client().get("/api/image")
    assert response.status_code == 204
