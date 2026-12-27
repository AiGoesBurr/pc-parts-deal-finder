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


def test_regional_paths_are_self_canonical_with_hreflang():
    client = app.test_client()
    home = client.get("/uk")
    assert home.status_code == 200
    html = home.get_data(as_text=True)
    assert 'href="http://localhost/uk/"' in html
    assert 'hreflang="en-GB"' in html
    assert 'hreflang="x-default"' in html
    assert 'href="/uk/deals"' in html

    category = client.get("/uk/category/cpu").get_data(as_text=True)
    assert 'href="http://localhost/uk/category/cpu"' in category
    assert 'href="/uk/deals"' in category
    assert 'hreflang="en-US"' in category
    assert 'hreflang="en-DE"' in category

    core = client.get("/sitemap-core.xml").get_data(as_text=True)
    assert "http://localhost/uk/category/cpu" in core
    assert "http://localhost/deals" in core
    assert "http://localhost/uk/deals" not in core
    assert "/watchlist" not in core
    parts = client.get("/sitemap-parts-1.xml").get_data(as_text=True)
    assert "http://localhost/uk/part/cpu/" in parts


def test_empty_adsense_env_uses_default(monkeypatch):
    monkeypatch.setenv("ADSENSE_CLIENT", "")
    client = app.test_client()
    html = client.get("/").get_data(as_text=True)
    assert 'content="ca-pub-2012616805883507"' in html
    ads = client.get("/ads.txt").get_data(as_text=True)
    assert "pub-2012616805883507" in ads


def test_onrender_host_uses_custom_canonical(monkeypatch):
    monkeypatch.setattr(
        app_module.alert_store, "BASE_URL", "https://pc-parts-an-deals.foo"
    )
    html = app.test_client().get(
        "/", base_url="https://pc-parts-an-deals.onrender.com"
    ).get_data(as_text=True)
    assert 'href="https://pc-parts-an-deals.foo/"' in html
    robots = app.test_client().get(
        "/robots.txt", base_url="https://pc-parts-an-deals.onrender.com"
    ).get_data(as_text=True)
    assert "https://pc-parts-an-deals.foo/sitemap.xml" in robots


def test_custom_domain_behind_http_proxy_uses_https_canonical(monkeypatch):
    monkeypatch.setenv("SITE_URL", "https://pc-parts-an-deals.foo")
    monkeypatch.setattr(
        app_module.alert_store, "BASE_URL", "https://pc-parts-an-deals.foo"
    )
    client = app.test_client()
    core = client.get(
        "/sitemap-core.xml", base_url="http://pc-parts-an-deals.foo"
    ).get_data(as_text=True)
    assert "https://pc-parts-an-deals.foo/deals" in core
    robots = client.get(
        "/robots.txt", base_url="http://pc-parts-an-deals.foo"
    ).get_data(as_text=True)
    assert "https://pc-parts-an-deals.foo/sitemap.xml" in robots


def test_query_region_redirects_to_path():
    client = app.test_client()
    response = client.get("/deals?region=uk&q=ssd")
    assert response.status_code == 301
    assert response.headers["Location"].endswith("/uk/deals?q=ssd")

    us = client.get("/us/category/cpu")
    assert us.status_code == 301
    assert us.headers["Location"].endswith("/category/cpu")

    regional = client.get("/it/category/cpu?region=us")
    assert regional.status_code == 301
    assert regional.headers["Location"].endswith("/category/cpu")


def test_region_switch_link_is_not_prefixed_back_to_the_same_region():
    html = app.test_client().get("/it/category/cpu").get_data(as_text=True)
    assert 'href="/category/cpu?region=us"' in html
    assert 'href="/it/category/cpu?region=us"' not in html


def test_part_short_link_keeps_the_active_region():
    response = app.test_client().get("/uk/part/intel-arc-b580")
    assert response.status_code == 301
    assert response.headers["Location"].endswith("/uk/part/gpu/intel-arc-b580")


def test_untrusted_host_is_rejected(monkeypatch):
    monkeypatch.setenv("SITE_URL", "https://pc-parts-an-deals.foo")
    client = app.test_client()
    assert client.get("/", base_url="https://evil.example").status_code == 400
    assert client.get(
        "/", base_url="https://pc-parts-an-deals.onrender.com"
    ).status_code == 400
    # The Render health probe path remains reachable on the onrender host.
    assert client.get(
        "/health", base_url="https://pc-parts-an-deals.onrender.com"
    ).status_code in (200, 503)


def test_sitemaps_do_not_skew_page_latency(monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "APP_STARTED_AT", 0)
    app_module._LATENCY_SAMPLES.clear()
    client = app.test_client()
    client.get("/sitemap.xml")
    client.get("/health")
    assert len(app_module._LATENCY_SAMPLES) == 0
    client.get("/")
    assert len(app_module._LATENCY_SAMPLES) == 1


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
