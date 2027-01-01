import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import cache
cache.CACHE_TTL = 10 ** 9
from app import app
import app as app_module

def test_pages():
    c = app.test_client()
    paths = ["/", "/category/cpu", "/category/gpu", "/category/prebuilt", "/build", "/watchlist", "/deals", "/compat", "/leaderboard", "/methodology", "/sources", "/status", "/privacy", "/savedbuilds", "/buildtemplates", "/about", "/contact", "/newsletter", "/notifications", "/account"]
    for p in paths:
        assert c.get(p).status_code == 200, p
    assert c.get("/health").status_code in (200, 503)


def test_export_csv_all_categories():
    c = app.test_client()
    for cat in app_module.CATS:
        response = c.get(f"/export/{cat}.csv")
        assert response.status_code == 200, cat
        assert response.mimetype == "text/csv"
        assert b"name" in response.data[:800], cat


def test_build_page_puts_the_price_warning_at_the_top():
    html = app.test_client().get("/build").get_data(as_text=True)
    assert "Prices come from PassMark and PCPartPicker snapshots" in html
    assert "alert alert-warning fw-bold" in html
    assert html.index("Prices come from PassMark") < html.index("PC build cost calculator")


def test_autobuild_uses_quality_storage_and_psu():
    import autobuild
    cache_data = app_module.get_data(region="us")
    result = autobuild.build_within_budget(cache_data, 1000)
    assert result["ok"]
    assert "NVME" in result["picks"]["storage"]["name"].upper()
    assert "GOLD" in result["picks"]["psu"]["name"].upper()


def test_build_page_shows_the_newegg_panel_only_when_enabled(monkeypatch):
    client = app.test_client()
    monkeypatch.setattr(app_module.newegg_quote, "enabled", lambda: True)
    enabled_html = client.get("/build").get_data(as_text=True)
    assert 'id="neweggQuote"' in enabled_html
    assert 'id="neweggQuoteBtn"' in enabled_html
    monkeypatch.setattr(app_module.newegg_quote, "enabled", lambda: False)
    disabled_html = client.get("/build").get_data(as_text=True)
    assert 'id="neweggQuote"' not in disabled_html
    assert 'id="neweggQuoteBtn"' not in disabled_html


def test_newegg_quote_route_uses_the_selected_parts(monkeypatch):
    monkeypatch.setattr(app_module.newegg_quote, "enabled", lambda: True)
    monkeypatch.setattr(app_module, "get_data", lambda region="us": {
        "cpus": [{"name": "Test CPU", "price": 100}],
        "gpus": [{"name": "Test GPU", "price": 200}],
    })
    captured = {}

    def fake_quote(parts, budget, use_case):
        captured.update(parts=parts, budget=budget, use_case=use_case)
        return {
            "ok": True,
            "budget": budget,
            "use_case": use_case,
            "items": [{
                "category": "cpu",
                "price": 250,
                "url": "https://www.newegg.com/p/19-118-628",
            }],
            "matched_count": 1,
            "parts_count": 2,
            "estimated_total": 300,
            "catalog_total": 300,
        }

    monkeypatch.setattr(app_module.newegg_quote, "quote", fake_quote)
    response = app.test_client().post("/api/newegg-quote", json={
        "budget": 1000,
        "use_case": "productivity",
        "parts": {
            "cpu": {"name": "Test CPU"},
            "gpu": {"name": "Test GPU"},
        },
    })
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["ok"] is True
    assert payload["items"][0]["url"].startswith("/go?")
    assert captured["budget"] == 1000
    assert captured["use_case"] == "productivity"
    assert captured["parts"]["cpu"]["catalog_price"] == 100
    assert captured["parts"]["gpu"]["catalog_price"] == 200


def test_newegg_quote_route_rejects_bad_input_and_unknown_parts(monkeypatch):
    monkeypatch.setattr(app_module.newegg_quote, "enabled", lambda: True)
    monkeypatch.setattr(app_module, "get_data", lambda region="us": {
        "cpus": [{"name": "Test CPU", "price": 100}],
    })
    client = app.test_client()
    assert client.post("/api/newegg-quote", json={}).status_code == 400
    assert client.post("/api/newegg-quote", json={
        "budget": "nan", "parts": {"cpu": {"name": "Test CPU"}}
    }).status_code == 400
    assert client.post("/api/newegg-quote", json={
        "budget": 1000, "parts": {"cpu": {"name": "Missing CPU"}}
    }).status_code == 400


def test_newegg_quote_route_is_hidden_when_not_configured(monkeypatch):
    monkeypatch.setattr(app_module.newegg_quote, "enabled", lambda: False)
    response = app.test_client().post("/api/newegg-quote", json={
        "budget": 1000, "parts": {"cpu": {"name": "Test CPU"}}
    })
    assert response.status_code == 503
    assert response.get_json()["ok"] is False


def test_newegg_quote_route_is_us_only(monkeypatch):
    monkeypatch.setattr(app_module.newegg_quote, "enabled", lambda: True)
    response = app.test_client().post("/api/newegg-quote?region=uk", json={
        "budget": 1000, "parts": {"cpu": {"name": "Test CPU"}}
    })
    assert response.status_code == 503
    assert "US region" in response.get_json()["message"]

def test_api_data():
    c = app.test_client()
    r = c.get("/api/data/cpu?eligible=1&limit=5")
    assert r.status_code == 200
    j = r.get_json()
    assert j["total"] >= 0
    assert isinstance(j["rows"], list)


def test_api_data_limit_is_clamped(monkeypatch):
    rows = [
        {"name": f"Test CPU {index}", "price": 100 + index, "value": 1000 - index}
        for index in range(700)
    ]
    monkeypatch.setattr(
        app_module, "get_data", lambda region="us": {"cpus": rows}
    )
    response = app.test_client().get("/api/data/cpu?limit=100000")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["total"] == 700
    assert app_module.MAX_DATA_LIMIT == 350
    assert len(payload["rows"]) == app_module.MAX_DATA_LIMIT


def test_api_data_storage_payload_stays_under_budget():
    response = app.test_client().get("/api/data/storage?limit=100000")
    assert response.status_code == 200
    assert len(response.data) < 250_000


def test_oversized_request_bodies_are_rejected():
    c = app.test_client()
    r = c.post(
        "/api/alerts",
        data=b"x" * (app.config["MAX_CONTENT_LENGTH"] + 1),
        content_type="application/json",
    )
    assert r.status_code == 413


def test_public_posts_reject_non_object_json(monkeypatch):
    client = app.test_client()
    assert client.post("/api/csp-report", json=[]).status_code == 204
    assert client.post("/api/vitals", json=[1]).status_code == 204
    monkeypatch.setattr(app_module.alert_store, "enabled", lambda: True)
    assert client.post("/api/alerts", json=[1]).status_code == 400


def test_malformed_external_urls_do_not_raise():
    assert app_module._safe_http_url("http://[") == ""
    assert app_module._is_direct_deal({"link": "http://["}) is False


def test_refresh_does_not_redirect_to_an_external_referrer(monkeypatch):
    monkeypatch.setenv("SCRAPE_TOKEN", "secret")
    monkeypatch.setattr(app_module, "get_data", lambda **kwargs: None)
    response = app.test_client().post(
        "/refresh",
        headers={"X-Scrape-Token": "secret", "Referer": "https://evil.example/"},
    )
    assert response.status_code == 302
    assert response.headers["Location"] == "/"


def test_autobuild_rejects_non_finite_budget():
    c = app.test_client()
    assert c.get("/api/autobuild?budget=nan").status_code == 400
    assert c.get("/api/autobuild?budget=inf").status_code == 400


def test_api_data_ignores_malformed_rows(monkeypatch):
    monkeypatch.setattr(app_module, "get_data", lambda region="us": {
        "cpus": [{"name": "Test CPU", "price": 100}, "bad row", None],
    })
    c = app.test_client()
    r = c.get("/api/data/cpu?q=test")
    assert r.status_code == 200
    payload = r.get_json()
    assert payload["total"] == 1
    assert payload["rows"][0]["name"] == "Test CPU"


def test_trust_fixes():
    c = app.test_client()
    home = c.get("/").get_data(as_text=True)
    assert "Visitors:" not in home
    assert "EPYC" not in home
    assert "Best value CPUs" in home
    assert "Email alerts are not available yet" not in home
    # Discontinued/legacy parts and server memory must not be front-page picks.
    assert "Intel 665p" not in home
    assert "S12III" not in home
    assert "M386A4G40DM0" not in home

    deep = c.get("/category/cpu?q=Ryzen").get_data(as_text=True)
    assert 'value="Ryzen"' in deep

    sub = c.post("/api/subscribe", data={"email": "test@example.com"})
    assert sub.status_code == 410
    live = c.get("/api/liveprice?q=rtx+5070")
    assert live.status_code == 410


def test_deal_classifier_and_dedupe():
    assert not app_module._is_pc_part("Narst Smart Baby Video Monitor")
    assert not app_module._is_pc_part("TORRAS COOLiFY Cyber AI Neck Air Conditioner")
    assert app_module._is_pc_part("GIGABYTE GAMING A16 16\" RTX 5070 Laptop")
    assert app_module._deal_category("GIGABYTE GAMING A16 16\" RTX 5070 Laptop") == "prebuilt"
    assert not app_module._is_pc_part("ORZbb Mini Magnetic Tiles Road Set with Travel Case")
    assert not app_module._is_pc_part("DJI Mic Mini Charging Case")
    assert not app_module._is_pc_part("ECO-WORTHY 24V 100Ah LiFePO4 Metal-Case Batteries")
    assert app_module._is_pc_part("AMD Ryzen 7 9800X3D Desktop Processor")
    assert app_module._is_strong_pc_deal("MSI GeForce RTX 5070 Ti Graphics Card $749")
    assert app_module._is_strong_pc_deal("Samsung 27\" Odyssey 1440p 180Hz Gaming Monitor $139")
    assert app_module._is_pc_part("[MOBO] ASUS B650E-F Gaming WiFi $199")
    assert app_module._deal_category("[MOBO] ASUS B650E-F Gaming WiFi $199") == "motherboard"
    assert app_module._deal_category("[CASE] Lian Li O11 Dynamic EVO $99") == "case"
    assert app_module._is_strong_pc_deal("[COOLER] Thermalright Peerless Assassin $35")
    assert not app_module._is_strong_pc_deal("Castrol 5qt GTX Full Synthetic Motor Oil $24")
    assert not app_module._is_strong_pc_deal("ZYTHRIN 8K WiFi Digital Camera $39")
    assert not app_module._is_strong_pc_deal("AMD Ryzen 9 Mini Desktop 32GB/1TB $989")
    assert app_module._is_pc_part("be quiet! Shadow Base 800 FX Mid-Tower ATX Gaming Case")
    assert app_module._deal_category("be quiet! Shadow Base 800 FX Mid-Tower ATX Gaming Case") == "case"
    assert not app_module._is_pc_part('Samsung 32" Class The Frame QLED Smart TV')
    assert app_module._deal_category('Samsung 32" Class The Frame QLED Smart TV') == "other"
    assert app_module._category_from_label("Case Power Supplies") == "psu"
    assert app_module._category_from_label("Laptops/Notebooks") is None
    assert app_module._category_from_label("VR Headsets") is None
    assert (app_module._canonical_deal_key("https://slickdeals.net/f/123-deal?utm_source=rss")
            == app_module._canonical_deal_key("https://slickdeals.net/f/123-deal/"))
    dell_a = app_module._deal_model_key('Dell S3426DW 34" 3440x1440 Monitor', 179.99)
    dell_b = app_module._deal_model_key("Dell 34 WQHD Monitor - S3426DW", 179.99)
    assert dell_a and dell_a == dell_b
    assert app_module._deal_model_key("GeForce RTX 5070", 599.99) is None
    assert app_module._deal_model_key("Radeon RX 9070", 599.99) is None


def test_power_tool_router_is_not_a_pc_router():
    title = ("Milwaukee M18 FUEL 18V Lithium-Ion Cordless Brushless 1/2 in. "
             "Router w/ 8.0Ah FORGE Battery $349")
    assert not app_module._is_pc_part(title)
    assert app_module._deal_category(title) == "other"
    assert app_module._is_known_non_pc_deal(title)
    assert not app_module._is_strong_pc_deal(title)
    jig = ("VEVOR Dovetail Jig, 12 in Width, Dove Tailing Router Jigs "
           "with 4 Router Bits & 3 Templates $79.19")
    assert app_module._is_known_non_pc_deal(jig)
    assert not app_module._is_pc_part(jig)
    assert app_module._deal_category(jig) == "other"
    assert app_module._is_pc_part("TP-Link Archer AX55 WiFi 6 Router")
    assert app_module._deal_category("TP-Link Archer AX55 WiFi 6 Router") == "router"


def test_baby_potty_deal_is_not_a_ups():
    title = ("[SnS, AC] $19.05 or $14.28 | Pull-Ups Boys/Girls Potty "
             "Training Pants at Amazon")
    assert not app_module._is_pc_part(title)
    assert app_module._deal_category(title) == "other"
    assert app_module._is_known_non_pc_deal(title)
    assert app_module._is_pc_part("APC UPS 1500VA Battery Backup")
    assert app_module._deal_category("APC UPS 1500VA Battery Backup") == "ups"


def test_complete_systems_are_prebuilts():
    laptops = [
        'MSI Titan 18 HX AI: 18" UHD+ 240Hz Mini-LED, Intel Ultra 9 290HX Plus, RTX 5090, 64GB DDR5, 2TB SSD, Win 11 Pro $4799.99',
        'Cert. Refurb: MSI Raider 16 Max HX (2026): 16" QHD+ 240Hz OLED, Intel Ultra 9 290HX Plus, RTX 5070Ti, 32GB DDR5, 1TB SSD $1849.99',
        '(Cert. Refurb) MSI Raider 18 HX AI: 18" 4K 120Hz Mini-LED, Intel Ultra 9 285HX, RTX 5080 16GB, 64GB DDR5, 1TB SSD $2699.99',
        'MSI Stealth A18 AI+ (2026): 18" UHD+ 120Hz Mini LED, Ryzen AI 9 365, RTX 5080, 32GB DDR5, 2TB SSD, Win 11 Pro $2899.99',
        'LG gram Max 17 (2026): 17" 2.5K IPS Touch, Intel Ultra 7 355, 16GB LPDDR5, 512GB SSD $999.99',
        'GEEKOM GeekBook M16: 16" FHD+ IPS, Intel Ultra 9 185H, 16GB LPDDR5, 512GB SSD, Win 11 Pro, 99.9Whr Battery $768.55',
    ]
    prebuilts = [
        'CyberPowerPC - Gaming Desktop - AMD Ryzen 7 8700F 2024 - NVIDIA GeForce RTX 5060 8GB - 16GB DDR5 Memory - 1TB SSD Storage - Black $1159.99',
        '$1800 WALMART iBUYPOWER Y40 Gaming Desktop - Intel Core i7 14700F, NVIDIA GeForce RTX 4070 12GB, 32GB DDR5 RGB RAM, 2TB NVMe SSD',
        'Thermaltake LCGS Quartz i1460 Gaming Desktop (Intel Core i5-14400F, ToughRam DDR4 3600Mhz 16GB RGB, RTX 5060, 1TB M.2, Wifi, Windows 11)',
        'iBuyPower RDY Element 9 Pro R08V2 Gaming Desktop:7800X3D, 9070 XT, 32GB Ram, 2TB + RDY TO PLAY Bundle $2449',
    ]
    for title in laptops + prebuilts:
        assert not app_module._is_known_non_pc_deal(title), title
        assert app_module._is_pc_part(title), title
        assert app_module._is_strong_pc_deal(title), title
        assert app_module._deal_category(title) == "prebuilt", title
    generic_laptop = "Acer Aspire 16 Laptop RTX 5070"
    assert app_module._deal_category(generic_laptop) == "prebuilt"
    laptop_memory = "Crucial 32GB DDR5-5600 SODIMM Laptop Memory"
    assert not app_module._is_complete_system(laptop_memory)
    assert app_module._is_pc_part(laptop_memory)
    assert app_module._deal_category(laptop_memory) == "memory"
    monitor = 'Acer XV275U F3: 27" 1440p 320Hz MiniLED IPS Gaming Monitor $249.99'
    assert app_module._is_pc_part(monitor)
    assert app_module._deal_category(monitor) == "monitor"
    portable = '15.6" Dopesplay 1080p FHD IPS 60Hz Portable Monitor with Battery'
    assert not app_module._is_known_non_pc_deal(portable)
    assert app_module._is_pc_part(portable)
    assert app_module._is_pc_part("AMD Ryzen 7 9800X3D Desktop Processor")


def test_home_audio_is_not_computer_speakers():
    titles = [
        "Sonos Symfonisk Smart WiFi speaker, IKEA Brooklyn $99",
        "Marshall Stanmore III Bluetooth Home Speaker - Black",
        "2-Pack Amazon Echo Dot Speakers (5th Gen) $55 + Free Shipping",
        "Jamo Speakers: 2x S 809 + 2x S 803 + 2x S 8 + S 81 + S 810 $399",
        "GCZ 100W TV Sound Bar w/ Dolby Digital Audio $16.65",
        "Tengsen MP3 Player with Bluetooth 5.3, Touch Screen and Speaker $23.75",
        "WiiM Amp Streaming Amplifier for Passive Speakers $263.2",
    ]
    for title in titles:
        assert not app_module._is_pc_part(title), title
        assert app_module._deal_category(title) == "other", title
    speakers = "Logitech Z623 2.1 Computer Speakers"
    assert app_module._is_pc_part(speakers)
    assert app_module._deal_category(speakers) == "speakers"
    edifier = "Edifier G1000 II RGB Compact Gaming Desktop Speakers (Black)"
    assert app_module._is_pc_part(edifier)
    assert app_module._deal_category(edifier) == "speakers"


def test_misrouted_deal_categories():
    assert app_module._deal_category(
        "GIGABYTE B650E Eagle WiFi 6E AMD AM5 E-ATX Motherboard w/ DDR5 & PCIe 5.0"
    ) == "motherboard"
    assert app_module._deal_category(
        "MSI MPG X870E Carbon WiFi 7 AM5 DDR5 ATX Motherboard"
    ) == "motherboard"
    assert app_module._deal_category(
        "ASUS ROG Strix Z890-E Gaming WiFi ATX Motherboard (LGA 1851, DDR5, WiFi 7)"
    ) == "motherboard"
    assert app_module._deal_category(
        "G.Skill Flare X5 32GB DDR5-6000 for B650 Motherboard"
    ) == "memory"
    assert app_module._deal_category(
        "APC Back-UPS 900VA 9-Outlet Battery Backup & Surge Protector"
    ) == "ups"
    assert app_module._deal_category(
        "APC 950VA/480W Backup Battery Power Supply for Home Office"
    ) == "ups"
    assert app_module._deal_category(
        "Zalman CNPS20X 140mm Dual-Tower ARGB CPU Air Cooler + Free Thermal Paste"
    ) == "cooler"
    assert app_module._deal_category(
        "ARCTIC MX-4 4g Thermal Paste w/ Spatula"
    ) == "thermal_paste"
    assert app_module._deal_category(
        "SanDisk 1TB Extreme Portable SSD (2000MB/s)"
    ) == "external_storage"
    assert app_module._deal_category(
        "Seagate - Expansion Portable HDD 4TB - Black"
    ) == "external_storage"
    assert app_module._deal_category(
        "Samsung SSD 9100 PRO 2TB, PCIe 5.0x4 M.2 2280, NVMe Internal Solid State Drive"
    ) == "storage"
    assert app_module._deal_category(
        "Hard Case for SanDisk Extreme Portable SSD"
    ) == "storage"
    assert app_module._deal_category(
        "Orico Magnetic M.2 NVMe SSD Enclosure"
    ) == "storage"
    assert app_module._correct_deal_category(
        {"title": "MSI MPG X870E Carbon WiFi 7 AM5 DDR5 ATX Motherboard", "cat": "memory"}
    )["cat"] == "motherboard"
    assert app_module._correct_deal_category(
        {"title": "APC Back-UPS 900VA 9-Outlet Battery Backup & Surge Protector",
         "cat": "surge_protector"}
    )["cat"] == "ups"
    assert app_module._correct_deal_category(
        {"title": "Zalman CNPS20X ARGB CPU Air Cooler + Free Thermal Paste",
         "cat": "thermal_paste"}
    )["cat"] == "cooler"
    assert app_module._correct_deal_category(
        {"title": "SanDisk 1TB Extreme Portable SSD", "cat": "storage"}
    )["cat"] == "external_storage"
    # Curated retailer categories must survive the correction pass.
    assert app_module._correct_deal_category(
        {"title": "Zalman CUBIX-G Micro-ATX PC Case, MATX Case", "cat": "case"}
    )["cat"] == "case"
    assert app_module._correct_deal_category(
        {"title": "ARCTIC Liquid Freezer III Pro 360mm All in One Liquid CPU Cooling Kit",
         "cat": "cooler"}
    )["cat"] == "cooler"
    assert app_module._correct_deal_category(
        {"title": "TP-LINK TL-SG1024 24-Port Unmanaged Gigabit Rackmount Switch",
         "cat": "network"}
    )["cat"] == "network"


def test_deal_product_dedupe_keeps_lower_price():
    title = "Corsair Virtuoso MAX Wireless Gaming Headset - Carbon"
    deals, seen = [], {}
    app_module._add_deal(
        deals, seen, title, "https://slickdeals.net/f/20450148",
        "MSRP $449.95", "", "Slickdeals", "Slickdeals", price=449.95,
    )
    app_module._add_deal(
        deals, seen, title, "https://slickdeals.net/f/20450160",
        "Sale $149.95", "", "Slickdeals", "Slickdeals", price=149.95,
    )
    assert len(deals) == 1
    assert deals[0]["price"] == 149.95
    assert deals[0]["link"].endswith("20450160")

    stored = [
        {"title": title, "source": "Slickdeals", "price": 149.95, "link": "a"},
        {"title": title, "source": "Slickdeals", "price": 449.95, "link": "b"},
    ]
    deduped = app_module._dedupe_deals(stored)
    assert len(deduped) == 1
    assert deduped[0]["price"] == 149.95


def test_cached_junk_deals_are_hidden(monkeypatch):
    import time
    good = {"title": "TP-Link Archer AX55 WiFi 6 Router", "link": "https://example.com/router",
            "cat": "router", "merchant": "Amazon", "source": "Slickdeals", "desc": ""}
    bad = {"title": "[SnS, AC] Pull-Ups Potty Training Pants", "link": "https://example.com/pullups",
           "cat": "ups", "merchant": "Amazon", "source": "Slickdeals", "desc": ""}
    monkeypatch.setattr(app_module, "_deals_cache", {
        "at": time.time(), "data": [bad, good], "loading": False,
        "sources": {}, "loaded": True,
    })
    result = app_module.fetch_deals()
    assert [d["title"] for d in result] == ["TP-Link Archer AX55 WiFi 6 Router"]


def test_cached_deals_get_categories_corrected_and_deduped(monkeypatch):
    import time
    base = {"merchant": "Amazon", "source": "Slickdeals", "desc": ""}
    mobo = {**base, "title": "MSI MPG X870E Carbon WiFi 7 AM5 DDR5 ATX Motherboard",
            "cat": "memory", "link": "https://example.com/mobo"}
    ups = {**base, "title": "APC Back-UPS 900VA Battery Backup & Surge Protector",
           "cat": "surge_protector", "link": "https://example.com/ups"}
    drive = {**base, "title": "SanDisk 1TB Extreme Portable SSD",
             "cat": "storage", "link": "https://example.com/drive"}
    laptop = {**base, "title": 'MSI Titan 18 HX AI: 18" UHD+ 240Hz, RTX 5090, 64GB DDR5, 2TB SSD, Win 11 Pro',
              "cat": "gpu", "link": "https://example.com/laptop"}
    title = "Corsair Virtuoso MAX Wireless Gaming Headset - Carbon"
    jbl_hi = {**base, "title": title, "cat": "headphones", "price": 449.95,
              "link": "https://example.com/jbl-hi"}
    jbl_lo = {**base, "title": title, "cat": "headphones", "price": 149.95,
              "link": "https://example.com/jbl-lo"}
    monkeypatch.setattr(app_module, "_deals_cache", {
        "at": time.time(), "data": [mobo, ups, drive, laptop, jbl_hi, jbl_lo],
        "loading": False, "sources": {}, "loaded": True,
    })
    result = app_module.fetch_deals()
    by_title = {d["title"]: d for d in result}
    assert by_title[mobo["title"]]["cat"] == "motherboard"
    assert by_title[ups["title"]]["cat"] == "ups"
    assert by_title[drive["title"]]["cat"] == "external_storage"
    assert by_title[laptop["title"]]["cat"] == "prebuilt"
    assert len([d for d in result if d["title"] == title]) == 1
    assert by_title[title]["price"] == 149.95


def test_prebuilt_deals_do_not_link_to_single_parts():
    title = "MSI GeForce RTX 5090 Gaming Desktop"
    key = app_module.gpu_model_key(title)
    assert key
    index = ({}, {key: {"name": "MSI GeForce RTX 5090", "price": 1999}})
    assert app_module._match_deal_part({"title": title}, index) is None


def test_prebuilt_category_is_available():
    c = app.test_client()
    assert c.get("/category/prebuilt").status_code == 200
    html = c.get("/deals?cat=prebuilt").get_data(as_text=True)
    assert "Prebuilts" in html


def test_sama_aio_is_a_cooler_not_a_prebuilt():
    title = (
        "360mm SAMA SM360 AIO Liquid CPU Cooler w/ LCD Display (Black) "
        "$49.99 + Free Shipping"
    )
    assert app_module._deal_category(title) == "cooler"
    deal = {"title": title, "cat": "prebuilt"}
    app_module._correct_deal_category(deal)
    assert deal["cat"] == "cooler"

    prebuilt = (
        "Skytech Gaming PC Desktop, Ryzen 7 9800X3D, RX 9070 XT, 32GB RAM, "
        "1TB SSD, Windows 11, 360 ARGB AIO"
    )
    assert app_module._deal_category(prebuilt) == "prebuilt"


def test_new_non_pc_deals_are_filtered():
    titles = [
        "LeapFrog 2-in-1 Laptop Touch Kids Learning Toy $17.99 + Free Shipping",
        "Elowen Adjustable Height Rolling Laptop Desk with Wheels $35.99",
        (
            "GoveeLife Smart Water Leak Detector 1s with High Alarm, 3 Sensors + "
            "Gateway1804ft Ultra-Long Range, WiFi Water Sensor with SMS/Email/APP "
            "Push, 5Yr Battery $39.59"
        ),
        (
            "Fosi Audio BT20A Pro 300W x2 Bluetooth 5.0 2-Channel Class D Stereo "
            "Amplifier $85.49 + Free Shipping"
        ),
    ]
    for title in titles:
        assert app_module._is_known_non_pc_deal(title), title
        assert not app_module._is_pc_part(title), title
        assert app_module._deal_category(title) == "other", title
        deal = {"title": title, "cat": "prebuilt"}
        app_module._correct_deal_category(deal)
        assert deal["cat"] == "other", title


def test_mini_workstation_is_prebuilt_not_gpu():
    title = (
        "ACEMAGIC G3A Mini Workstation Intel Core i9-13900F+NVIDIA RTX 2000Ada "
        "32GB RAM+1TB SSD $1799"
    )
    assert app_module._is_complete_system(title)
    assert app_module._deal_category(title) == "prebuilt"
    deal = {"title": title, "cat": "gpu"}
    app_module._correct_deal_category(deal)
    assert deal["cat"] == "prebuilt"


def test_cpu_fan_word_order_is_cooler():
    title = "Thermalright TL-S12R CPU Reverse Fan Black $3.39 $3.35"
    assert app_module._deal_category(title) == "cooler"
    deal = {"title": title, "cat": "cpu"}
    app_module._correct_deal_category(deal)
    assert deal["cat"] == "cooler"

    prebuilt = (
        "Skytech Gaming PC Desktop, Ryzen 7 9800X3D, RX 9070 XT, 32GB RAM, "
        "1TB SSD, Windows 11, 360 ARGB AIO, CPU Fan"
    )
    assert app_module._deal_category(prebuilt) == "prebuilt"


def test_genuine_laptop_with_battery_is_still_prebuilt():
    title = (
        'HP OmniBook 3 16" Laptop, Copilot+ PC, Snapdragon X (2025), '
        "16GB RAM, 512GB SSD, +33 Hour Battery, Windows 11 Home $549.99"
    )
    assert not app_module._is_known_non_pc_deal(title)
    assert app_module._deal_category(title) == "prebuilt"


def test_deals_render_source_label(monkeypatch):
    import time
    from datetime import datetime, timedelta, timezone
    deal = {
        "title": "Test RTX 5070 Deal", "link": "https://example.com/deal", "desc": "",
        "pubDate": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
        "price": 499.99, "cat": "gpu",
        "merchant": "Amazon", "source": "TechBargains", "image": None,
        "was_price": 599.99, "badge": "Lowest price in 30 days",
    }
    monkeypatch.setattr(app_module, "_deals_cache",
                        {"at": time.time(), "data": [deal], "loading": False})
    html = app.test_client().get("/deals").get_data(as_text=True)
    assert "via TechBargains" in html
    assert "$499.99" in html
    assert "$599.99" in html
    assert "Lowest price in 30 days" in html
    assert "Test RTX 5070 Deal" in html


def test_newegg_deal_parser():
    payload = {"TodayItems": [
        {"ItemBase": {
            "Item": "17-139-336",
            "Description": {"Title": "CORSAIR RMe Series RM850e 850 W Power Supply",
                            "BulletDescription": "Fully Modular PSU"},
            "FinalPrice": 94.99,
            "OriginalUnitPrice": 144.99,
            "Instock": True,
            "IsLowestPrice": True,
            "Image": {"Normal": {"ImageName": "17-139-336-06.png"}},
            "Category": {"RealCategoryName": "Case"},
            "Subcategory": {"RealSubCategoryDescription": "Power Supplies"},
        }},
        {"ItemBase": {
            "Item": "34-360-455",
            "Description": {"Title": "Acer Aspire 16 Laptop RTX 5070"},
            "FinalPrice": 599.99,
            "Instock": True,
            "Category": {"RealCategoryName": "Notebooks"},
            "Subcategory": {"RealSubCategoryDescription": "Notebooks"},
        }},
        {"ItemBase": {
            "Item": "17-000-001",
            "Description": {"Title": "Sold Out 850 W Power Supply"},
            "FinalPrice": 79.99,
            "Instock": False,
            "Category": {"RealCategoryName": "Case"},
            "Subcategory": {"RealSubCategoryDescription": "Power Supplies"},
        }},
    ]}
    deals, seen = [], {}
    app_module._parse_newegg_deals(payload, deals, seen, now="2026-11-28T12:00:00+00:00")
    assert len(deals) == 2
    deal = deals[0]
    assert deal["source"] == "Newegg"
    assert deal["cat"] == "psu"
    assert deal["price"] == 94.99
    assert deal["was_price"] == 144.99
    assert deal["badge"] == "Lowest price in 30 days"
    assert deal["link"] == "https://www.newegg.com/p/17-139-336"
    assert deal["image"].endswith("17-139-336-06.png")
    laptop = next(d for d in deals if "Aspire 16" in d["title"])
    assert laptop["cat"] == "prebuilt"
    assert deal["desc"] == "Fully Modular PSU"
    assert abs(deal["discount_pct"] - 34.5) < 0.1


def test_microcenter_deal_parser():
    html = """
    <ul>
      <li class="product_wrapper">
        <a class="image2 productClickItemV2" data-category="Power Supplies"
           href="/product/704890/montech" data-price="99.99">
          <img class="SearchResultProductImage"
               src="https://productimages.microcenter.com/0704890_987511.jpg">
        </a>
        <div class="pDescription"><div class="h2">
          <a class="productClickItemV2" data-category="Power Supplies"
             href="/product/704890/montech" data-price="99.99">Montech CENTURY II 850 Watt 80 Plus Gold ATX Fully Modular Power Supply</a>
        </div></div>
        <div class="price_wrapper">
          <div class="stock"><span class="availabilityTrunc">Usually ships in 5-7 business days.</span></div>
          <div class="price">
            <div class="standardDiscount"><strike>$129.99</strike></div>
            <span itemprop="price">$99.99</span>
          </div>
          <div class="highlight">Black Friday Deal</div>
        </div>
      </li>
      <li class="product_wrapper">
        <a class="image2 productClickItemV2" data-category="Laptops/Notebooks"
           href="/product/1/laptop"><img class="SearchResultProductImage" src="/laptop.jpg"></a>
        <div class="pDescription"><div class="h2">
          <a class="productClickItemV2" data-category="Laptops/Notebooks"
             href="/product/1/laptop">Dell 15 Laptop Computer - Intel Core Ultra 7</a>
        </div></div>
        <div class="price_wrapper"><div class="price"><span itemprop="price">$849.99</span></div></div>
      </li>
      <li class="product_wrapper">
        <a class="image2 productClickItemV2" data-category="VR Headsets"
           href="/product/2/quest"><img class="SearchResultProductImage" src="/quest.jpg"></a>
        <div class="pDescription"><div class="h2">
          <a class="productClickItemV2" data-category="VR Headsets"
             href="/product/2/quest">Meta Quest 3S All-In-One Headset</a>
        </div></div>
        <div class="price_wrapper"><div class="price"><span itemprop="price">$297.99</span></div></div>
      </li>
    </ul>
    """
    deals, seen = [], {}
    app_module._parse_microcenter_deals(html, deals, seen, now="2026-11-28T12:00:00+00:00")
    assert len(deals) == 1
    deal = deals[0]
    assert deal["source"] == "Micro Center"
    assert deal["cat"] == "psu"
    assert deal["price"] == 99.99
    assert deal["was_price"] == 129.99
    assert deal["badge"] == "Black Friday Deal"
    assert deal["link"].startswith("https://www.microcenter.com/product/704890/")
    assert deal["image"].startswith("https://productimages.microcenter.com/")
    assert deal["discount_pct"] == 23.1


def test_newegg_falls_back_to_slickdeals_when_api_is_blocked(monkeypatch):
    monkeypatch.setattr(
        app_module, "_newegg_payload", lambda: (None, "403 Forbidden")
    )
    captured = {}

    def fake_fallback(query, deals, seen, source, merchant):
        captured.update(
            query=query, source=source, merchant=merchant
        )
        return 3, None

    monkeypatch.setattr(app_module, "_fetch_slickdeals_query", fake_fallback)
    count, error, note = app_module._fetch_newegg_deals([], {})
    assert count == 3
    assert error is None
    assert "Slickdeals" in note
    assert captured == {
        "query": "newegg", "source": "Newegg", "merchant": "Newegg"
    }


def test_microcenter_falls_back_to_slickdeals_when_pages_are_blocked(monkeypatch):
    monkeypatch.setattr(
        app_module, "_fetch_microcenter_direct",
        lambda deals, seen: (0, "403 Forbidden", None),
    )
    captured = {}

    def fake_fallback(query, deals, seen, source, merchant):
        captured.update(
            query=query, source=source, merchant=merchant
        )
        return 2, None

    monkeypatch.setattr(app_module, "_fetch_slickdeals_query", fake_fallback)
    count, error, note = app_module._fetch_microcenter_deals([], {})
    assert count == 2
    assert error is None
    assert "Slickdeals" in note
    assert captured == {
        "query": "micro center", "source": "Micro Center",
        "merchant": "Micro Center",
    }


def test_slickdeals_fallback_only_keeps_matching_retailer_items(monkeypatch):
    import requests

    class FakeResponse:
        content = b"""<?xml version="1.0"?>
        <rss><channel>
          <item><title>AMD Ryzen 5 7600X CPU $129.99</title>
            <link>https://slickdeals.net/f/1</link>
            <description>In-store pickup at Micro Center.</description>
            <pubDate>Sat, 05 Dec 2026 12:00:00 GMT</pubDate></item>
          <item><title>ASUS GeForce RTX 5070 Graphics Card $499.99</title>
            <link>https://slickdeals.net/f/2</link>
            <description>Newegg has this graphics card on sale.</description>
            <pubDate>Sat, 05 Dec 2026 12:00:00 GMT</pubDate></item>
        </channel></rss>"""

        def raise_for_status(self):
            pass

    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: FakeResponse())
    deals, seen = [], {}
    count, error = app_module._fetch_slickdeals_query(
        "newegg", deals, seen, "Newegg", "Newegg"
    )
    assert error is None
    assert count == 1
    assert deals[0]["title"].startswith("ASUS GeForce RTX 5070")


def test_direct_deal_requires_the_retailer_host():
    assert app_module._is_direct_deal({
        "source": "Newegg",
        "link": "https://www.newegg.com/p/19-118-628",
    })
    assert not app_module._is_direct_deal({
        "source": "Newegg",
        "link": "https://slickdeals.net/f/123",
    })
    assert app_module._is_direct_deal({
        "source": "Micro Center",
        "link": "https://www.microcenter.com/product/123",
    })


def test_reddit_is_opt_in_without_oauth_credentials(monkeypatch):
    monkeypatch.delenv("REDDIT_CLIENT_ID", raising=False)
    monkeypatch.delenv("REDDIT_CLIENT_SECRET", raising=False)
    assert app_module._reddit_access_token() == (None, None)


def test_reddit_oauth_path(monkeypatch):
    import requests
    import time

    class FakeToken:
        def raise_for_status(self):
            pass

        def json(self):
            return {"access_token": "token-123"}

    class FakeListing:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": {"children": [{"data": {
                "title": "[GPU] ASUS RTX 5070 Graphics Card $499.99",
                "url": "https://example.com/gpu",
                "permalink": "/r/buildapcsales/comments/x",
                "created_utc": time.time(),
                "selftext": "",
            }}]}}

    monkeypatch.setenv("REDDIT_CLIENT_ID", "client")
    monkeypatch.setenv("REDDIT_CLIENT_SECRET", "secret")
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: FakeToken())
    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: FakeListing())
    deals, seen = [], {}
    count, error, note = app_module._fetch_reddit_deals(deals, seen)
    assert count == 1
    assert error is None
    assert note == "Reddit OAuth"


def test_reddit_deal_parser(monkeypatch):
    import requests
    import time

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": {"children": [{"data": {
                "title": "[MOBO] ASUS B650E-F Gaming WiFi $199.99",
                "url": "https://example.com/mobo",
                "permalink": "/r/buildapcsales/comments/x",
                "created_utc": time.time(),
                "selftext": "",
            }}]}}

    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: FakeResponse())
    deals, seen = [], {}
    app_module._fetch_reddit_deals(deals, seen)
    assert deals
    assert deals[0]["source"] == "r/buildapcsales"
    assert deals[0]["cat"] == "motherboard"
    assert deals[0]["price"] == 199.99


def _sample_deal(title, link, source, cat, price, was_price=None, merchant=None):
    from app import _deal_discount
    from datetime import datetime, timedelta, timezone
    deal = {
        "title": title, "link": link, "desc": "",
        "pubDate": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
        "price": price, "cat": cat, "merchant": merchant or source, "source": source,
        "image": None, "was_price": was_price, "badge": None,
    }
    deal["discount_pct"] = _deal_discount(deal)
    return deal


def _install_deals(monkeypatch, deals, sources=None):
    import time
    monkeypatch.setattr(app_module, "_deals_cache", {
        "at": time.time(), "data": deals, "loading": False,
        "sources": sources or {}, "loaded": True,
    })


def test_deal_filters_and_discount_sort(monkeypatch):
    deals = [
        _sample_deal("RTX 5070 Newegg", "https://www.newegg.com/p/a", "Newegg", "gpu", 499.99, 649.99),
        _sample_deal("RTX 5070 Slickdeals", "https://slickdeals.net/f/1", "Slickdeals", "gpu", 489.99),
        _sample_deal("27 inch monitor", "https://www.microcenter.com/product/1", "Micro Center", "monitor", 199.99, 249.99),
        _sample_deal("1TB SSD", "https://www.newegg.com/p/b", "Newegg", "storage", 99.99, 109.99),
    ]
    _install_deals(monkeypatch, deals)

    direct = app_module.fetch_deals(q="rtx", direct=True, min_off=10)
    assert [d["title"] for d in direct] == ["RTX 5070 Newegg"]

    discounted = app_module.fetch_deals(min_off=20)
    assert {d["title"] for d in discounted} == {"RTX 5070 Newegg", "27 inch monitor"}

    by_discount = app_module.fetch_deals(sort="discount")
    assert by_discount[0]["title"] == "RTX 5070 Newegg"


def test_direct_deal_detection():
    assert app_module._is_direct_deal(
        {"source": "TechBargains", "link": "https://www.amazon.com/dp/B0TEST"}
    )
    assert app_module._is_direct_deal(
        {"source": "Newegg", "link": "https://www.newegg.com/p/1"}
    )
    assert not app_module._is_direct_deal(
        {"source": "Slickdeals", "link": "https://slickdeals.net/f/1"}
    )
    assert not app_module._is_direct_deal(
        {"source": "DealNews", "link": "https://www.dealnews.com/x"}
    )


def test_deals_route_filters(monkeypatch):
    deals = [
        _sample_deal("RTX 5070 Newegg", "https://www.newegg.com/p/a", "Newegg", "gpu", 499.99, 649.99),
        _sample_deal("RTX 5070 Slickdeals", "https://slickdeals.net/f/1", "Slickdeals", "gpu", 489.99),
    ]
    _install_deals(monkeypatch, deals)
    html = app.test_client().get("/deals?q=rtx&direct=1&min_off=10").get_data(as_text=True)
    assert "RTX 5070 Newegg" in html
    assert "RTX 5070 Slickdeals" not in html
    assert "Direct retailers only" in html
    assert "-23%" in html


def test_source_health_render(monkeypatch):
    _install_deals(monkeypatch, [_sample_deal("Test GPU", "https://example.com/gpu", "Newegg", "gpu", 499.99)], {
        "Newegg": {
            "last_attempt": "2026-11-28T12:00:00+00:00",
            "last_success": "2026-11-28T12:00:00+00:00",
            "count": 22, "error": None,
        },
        "Micro Center": {
            "last_attempt": "2026-11-28T12:00:00+00:00",
            "last_success": None,
            "count": 0, "error": "403 Forbidden",
        },
    })
    html = app.test_client().get("/sources").get_data(as_text=True)
    assert "Deal source health" in html
    assert "Newegg" in html
    assert "Micro Center" in html
    assert "403 Forbidden" in html
    assert "Degraded" in html


def test_exact_retailer_url():
    assert app_module._exact_retailer_url(
        {"link": "https://www.newegg.com/p/N82E16817139336"}
    ) == "https://www.newegg.com/p/N82E16817139336"
    assert app_module._exact_retailer_url(
        {"price_link": "https://www.newegg.com/p/N82E16819118224", "price_source": "Newegg"}
    ) == "https://www.newegg.com/p/N82E16819118224"
    assert app_module._exact_retailer_url({"link": "https://pcpartpicker.com/product/x"}) is None
    assert app_module._retailer_label({"price_link": "x", "price_source": "Newegg"}) == "Newegg"


def test_price_history_compare_and_cheapest_pages(monkeypatch):
    rows = [
        {"name": "AMD Ryzen 7 9800X3D", "price": 479.99, "mark": 41000,
         "value": 85.4, "socket": "AM5", "cores": 8, "threads": 16},
        {"name": "AMD Ryzen 7 9700X", "price": 299.99, "mark": 36000,
         "value": 120.0, "socket": "AM5", "cores": 8, "threads": 16},
    ]
    monkeypatch.setattr(
        app_module, "get_data",
        lambda region="us": {"cpus": rows, "_saved_at": 1_700_000_000},
    )
    monkeypatch.setattr(
        app_module, "get_price_history",
        lambda cat, name, region: [
            {"ts": 1_700_000_000, "price": 499.99},
            {"ts": 1_700_086_400, "price": 459.99},
        ],
    )
    client = app.test_client()
    history = client.get("/price-history/cpu/amd-ryzen-7-9800x3d")
    assert history.status_code == 200
    assert "price history" in history.get_data(as_text=True).lower()
    compare = client.get("/compare/cpu/amd-ryzen-7-9800x3d/vs/amd-ryzen-7-9700x")
    assert compare.status_code == 200
    html = compare.get_data(as_text=True)
    assert "AMD Ryzen 7 9800X3D" in html and "AMD Ryzen 7 9700X" in html
    cheapest = client.get("/cheapest/cpu")
    assert cheapest.status_code == 200
    sitemap = client.get("/sitemap-core.xml").get_data(as_text=True)
    assert "/cheapest/cpu" in sitemap
    seo = client.get("/sitemap-seo.xml")
    assert seo.status_code == 200
    seo_body = seo.get_data(as_text=True)
    assert "/price-history/cpu/" in seo_body
    assert "/compare/cpu/" in seo_body
    assert "max-age=60" in seo.headers.get("Cache-Control", "")
    for match in __import__("re").findall(r"/compare/[^<]+", seo_body):
        parts = match.split("/vs/")
        if len(parts) == 2:
            assert parts[0].rsplit("/", 1)[-1] != parts[1]


def test_best_under_page_filters_by_budget(monkeypatch):
    rows = [
        {"name": "Ryzen 7 9800X3D", "price": 479.99, "mark": 41000, "value": 85.4},
        {"name": "Ryzen 9 9950X3D", "price": 699.99, "mark": 50000, "value": 71.4},
        {"name": "Threadripper PRO 5995WX", "price": 5000, "mark": 90000, "value": 18.0},
    ]
    monkeypatch.setattr(app_module, "_rows", lambda cat: rows)
    html = app.test_client().get("/best/cpu/under/1000").get_data(as_text=True)
    assert "Best CPUs under $1000" in html
    assert "Ryzen 7 9800X3D" in html
    assert "Threadripper PRO 5995WX" not in html
    sitemap = app.test_client().get("/sitemap-core.xml").get_data(as_text=True)
    assert "/best/cpu/under/1000" in sitemap


def test_build_parts_endpoint_returns_only_build_fields(monkeypatch):
    rows = [{
        "name": "AMD Ryzen 7 9800X3D", "price": 479.99, "socket": "AM5",
        "tdp": 120, "mark": 41000, "value": 85.4, "brand": "AMD",
    }]
    monkeypatch.setattr(app_module, "_rows", lambda cat: rows)
    response = app.test_client().get("/api/build-parts/cpu?region=us")
    payload = response.get_json()
    assert "s-maxage=1800" in response.headers.get("Cache-Control", "")
    assert payload["cat"] == "cpu"
    row = payload["rows"][0]
    assert row["name"] == "AMD Ryzen 7 9800X3D"
    assert row["socket"] == "AM5"
    assert "brand" not in row


def test_api_error_responses_are_not_cacheable():
    response = app.test_client().get("/api/build-parts/not-real?region=us")
    assert response.status_code == 404
    assert response.headers.get("Cache-Control") == "no-store"


def test_build_page_versions_build_parts_requests():
    html = app.test_client().get("/build").get_data(as_text=True)
    assert 'const DATA_VERSION = "' in html
    assert "&v=" in html


def test_compare_parts_endpoint_returns_only_selected_rows(monkeypatch):
    rows = [
        {"name": "CPU A", "price": 100, "value": 1.0},
        {"name": "CPU B", "price": 200, "value": 2.0},
        {"name": "CPU C", "price": 300, "value": 3.0},
    ]
    monkeypatch.setattr(app_module, "_rows", lambda cat: rows)
    payload = app.test_client().get(
        "/api/compare-parts/cpu?name=CPU%20B&name=CPU%20A"
    ).get_json()
    assert [row["name"] for row in payload["rows"]] == ["CPU B", "CPU A"]
    assert all(row["slug"] for row in payload["rows"])


def test_api_data_exposes_exact_buy_url(monkeypatch):
    row = {
        "name": "Test SSD", "brand": "Test", "price": 99.99, "value": 1.0,
        "link": "https://www.newegg.com/p/N82E16820156416", "source": "Newegg",
    }
    monkeypatch.setattr(app_module, "_rows", lambda cat: [row])
    payload = app.test_client().get("/api/data/storage?limit=1").get_json()
    buy_url = payload["rows"][0]["buy_url"]
    assert buy_url.startswith("/go?")
    assert "N82E16820156416" in buy_url
    assert payload["rows"][0]["buy_label"] == "Newegg"


def test_deals_show_stale_badge_and_report_action(monkeypatch):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    deal = {
        "title": "AMD Ryzen 7 9800X3D 8-Core Desktop CPU",
        "link": "https://example.com/deal",
        "desc": "",
        "pubDate": (now - timedelta(days=6)).isoformat(),
        "price": 399.99,
        "cat": "cpu",
        "merchant": "Example",
        "source": "Example",
        "image": None,
        "was_price": None,
        "discount_pct": None,
        "badge": None,
    }
    monkeypatch.setattr(app_module, "_deals_cache", {
        "at": now.timestamp(), "data": [deal], "loading": False,
        "sources": {}, "loaded": True,
    })
    client = app.test_client()
    hidden = client.get("/deals").get_data(as_text=True)
    assert "AMD Ryzen 7 9800X3D 8-Core Desktop CPU" not in hidden
    html = client.get("/deals?stale=1").get_data(as_text=True)
    assert "Price may be stale" in html
    assert "data-report-link=\"https://example.com/deal\"" in html
    assert "Report this deal" in html


def test_ensure_deals_loaded_from_snapshot(monkeypatch):
    snapshot = {
        "_saved_at": 123.0,
        "deals": [{"title": "Persisted GPU", "link": "https://example.com/gpu",
                   "price": 499.99, "was_price": 599.99}],
        "sources": {"Newegg": {"count": 1, "error": None}},
    }
    monkeypatch.setattr(
        app_module.deal_store, "load_with_status",
        lambda: (snapshot, False),
    )
    monkeypatch.setattr(app_module, "_deals_cache", {
        "at": 0, "data": [], "loading": False, "sources": {}, "loaded": False,
    })
    app_module._ensure_deals_loaded()
    assert app_module._deals_cache["data"][0]["title"] == "Persisted GPU"
    assert app_module._deals_cache["data"][0]["discount_pct"] == 16.7
    assert app_module._deals_cache["sources"]["Newegg"]["count"] == 1


def test_source_state_keeps_last_success_on_error():
    state = app_module._merge_source_state(
        {"Newegg": {"last_attempt": "2026-11-28T13:00:00+00:00", "last_success": None,
                    "count": 0, "error": "timeout", "duration": 1.0}},
        {"Newegg": {"last_attempt": "2026-11-28T12:00:00+00:00",
                    "last_success": "2026-11-28T12:00:00+00:00", "count": 22}},
    )
    assert state["Newegg"]["last_success"] == "2026-11-28T12:00:00+00:00"
    assert state["Newegg"]["count"] == 22


def test_refresh_auth_fails_closed(monkeypatch):
    monkeypatch.delenv("SCRAPE_TOKEN", raising=False)
    monkeypatch.delenv("ENABLE_REFRESH", raising=False)
    c = app.test_client()
    assert c.post("/refresh").status_code == 403
    assert c.post("/api/scrape").status_code == 403
    monkeypatch.setenv("ENABLE_REFRESH", "1")
    assert c.post("/refresh").status_code == 403
    assert c.post("/api/scrape").status_code == 403


def test_part_page_rendering_and_redirect():
    c = app.test_client()
    page = c.get("/part/gpu/intel-arc-b580")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "Intel Arc B580" in html
    assert "application/ld+json" in html
    assert "AggregateOffer" in html
    assert "Add to build" in html

    short = c.get("/part/intel-arc-b580")
    assert short.status_code == 301
    assert short.headers["Location"].endswith("/part/gpu/intel-arc-b580")
    assert c.get("/part/gpu/not-a-real-part").status_code == 404

    api = c.get("/api/data/gpu?q=Arc+B580&limit=1").get_json()
    assert api["rows"][0]["slug"] == "intel-arc-b580"
    sitemap = c.get("/sitemap.xml").get_data(as_text=True)
    assert "/sitemap-parts-1.xml" in sitemap
    parts = c.get("/sitemap-parts-1.xml").get_data(as_text=True)
    assert "/part/gpu/intel-arc-b580" in parts


def test_part_page_image_error_handler_survives_empty_history(monkeypatch):
    monkeypatch.setattr(app_module, "get_price_history", lambda cat, name, region: [])
    html = app.test_client().get("/part/gpu/intel-arc-b580").get_data(as_text=True)
    assert 'img[data-hide-on-error]' in html
    assert "img.naturalWidth === 0" in html


def test_part_sitemap_caps_low_value_rows(monkeypatch):
    rows = [
        {"name": f"Test Part {i}", "price": 100, "value": i}
        for i in range(1, 6)
    ]
    fake = {"_saved_at": 123, "cpus": rows}
    monkeypatch.setattr(app_module, "get_data", lambda region=None: fake)
    monkeypatch.setattr(app_module, "is_eligible", lambda cat, row: True)
    monkeypatch.setattr(app_module, "PART_SITEMAP_LIMIT", 2)
    monkeypatch.setattr(app_module, "_PART_SITEMAP_SET_CACHE", {})
    sets = app_module._part_sitemap_sets("zz")
    assert sets["cpu"] == {
        app_module.part_slug("Test Part 5"),
        app_module.part_slug("Test Part 4"),
    }


def test_low_value_eligible_part_remains_indexable(monkeypatch):
    rows = [
        {"name": f"Index Part {i}", "price": 100, "value": i}
        for i in range(1, 6)
    ]
    rows.append({"name": "Index Part Missing Spec", "price": 50, "value": 1})
    rows.append({"name": "Index Part No Price", "price": None, "value": 1})
    psus = [
        {"name": "Corsair RM850x", "price": 129.99},
        {"name": "Refurbished Corsair RM850x", "price": 100},
        {"name": "Unbranded PSU", "price": 50},
    ]
    storage = [
        {"name": "Samsung 990 PRO 2TB", "price": 199.99},
        {"name": "Refurbished Samsung 990 PRO 2TB", "price": 149.99},
        {"name": "Intel Xeon Gold 6148", "price": 500},
    ]
    fake = {
        "_saved_at": 456, "cpus": rows, "psu": psus, "storage": storage,
    }
    eligible_names = {f"Index Part {i}" for i in range(1, 6)}
    monkeypatch.setattr(app_module, "get_data", lambda region=None: fake)
    monkeypatch.setattr(
        app_module, "is_eligible",
        lambda cat, row: row["name"] in eligible_names,
    )
    monkeypatch.setattr(app_module, "PART_SITEMAP_LIMIT", 2)
    monkeypatch.setattr(app_module, "_PART_SITEMAP_SET_CACHE", {})
    monkeypatch.setattr(app_module, "_PART_INDEXABLE_SET_CACHE", {})
    sets = app_module._part_sitemap_sets("zz")
    assert sets["cpu"] == {
        app_module.part_slug("Index Part 5"),
        app_module.part_slug("Index Part 4"),
    }
    assert app_module._part_is_indexable("cpu", "Index Part 1", "zz") is True
    # Priced rows that fail is_eligible are only indexable when they are on the
    # demand whitelist, not simply because they have a price.
    assert app_module._part_is_indexable(
        "cpu", "Index Part Missing Spec", "zz"
    ) is False
    assert app_module._part_is_indexable("psu", "Corsair RM850x", "zz") is True
    assert app_module._part_is_indexable(
        "storage", "Samsung 990 PRO 2TB", "zz"
    ) is True
    assert app_module._part_is_indexable(
        "psu", "Refurbished Corsair RM850x", "zz"
    ) is False
    assert app_module._part_is_indexable(
        "storage", "Refurbished Samsung 990 PRO 2TB", "zz"
    ) is False
    assert app_module._part_is_indexable("psu", "Unbranded PSU", "zz") is False
    assert app_module._part_is_indexable(
        "storage", "Intel Xeon Gold 6148", "zz"
    ) is False
    assert app_module._part_is_indexable("cpu", "Index Part No Price", "zz") is False


def test_deal_refresh_after_failed_remote_load_does_not_mirror_empty_snapshot(
        monkeypatch):
    import requests
    monkeypatch.delenv("REDDIT_CLIENT_ID", raising=False)
    monkeypatch.delenv("REDDIT_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(
        app_module.deal_store, "load_with_status", lambda: ({}, True)
    )
    monkeypatch.setattr(app_module, "_deals_cache", {
        "at": 0, "data": [], "loading": False, "sources": {}, "loaded": False,
    })
    monkeypatch.setattr(
        app_module, "_fetch_newegg_deals",
        lambda deals, seen: (0, "offline", None),
    )
    monkeypatch.setattr(
        app_module, "_fetch_microcenter_deals",
        lambda deals, seen: (0, "offline", None),
    )
    monkeypatch.setattr(
        app_module.retailer_api, "fetch_all", lambda: ([], {})
    )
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
    assert saves["payload"]["deals"] == []
    assert saves["remote"] is False
    assert app_module._deals_cache["data"] == []


def test_seo_sitemap_is_memoized(monkeypatch):
    calls = []
    client = app.test_client()
    monkeypatch.setattr(app_module, "_available_regions", lambda: ["us"])
    monkeypatch.setattr(app_module, "get_data", lambda region="us": {"_saved_at": 999})
    monkeypatch.setattr(app_module, "_sitemap_base", lambda: "https://example.test")
    monkeypatch.setattr(
        app_module, "_seo_sitemap_urls",
        lambda: calls.append(1) or ["/price-history/cpu/x"],
    )
    app_module._SEO_SITEMAP_CACHE.clear()
    first = client.get("/sitemap-seo.xml")
    second = client.get("/sitemap-seo.xml")
    assert first.status_code == 200 and second.status_code == 200
    assert calls == [1]
    assert "https://example.test/price-history/cpu/x" in first.get_data(as_text=True)


def test_hidden_deal_matches_canonical_url(monkeypatch):
    deals = [
        {"title": "Test Deal A", "link": "https://slickdeals.net/f/123?utm_source=x",
         "cat": "gpu", "source": "Slickdeals", "price": 100, "pubDate": ""},
        {"title": "Test Deal B", "link": "https://slickdeals.net/f/999",
         "cat": "gpu", "source": "Slickdeals", "price": 100, "pubDate": ""},
    ]
    monkeypatch.setattr(app_module, "_deals_cache", {
        "at": app_module._time.time(), "data": deals,
        "loading": False, "sources": {}, "loaded": True,
    })
    monkeypatch.setattr(
        app_module.deal_reports, "hidden_links",
        lambda: {"https://slickdeals.net/f/123"},
    )
    monkeypatch.setattr(app_module.deal_verify, "check_for", lambda link: None)
    monkeypatch.setattr(app_module, "_deal_is_dead", lambda deal: False)
    result = app_module.fetch_deals()
    links = [deal["link"] for deal in result]
    assert "https://slickdeals.net/f/123?utm_source=x" not in links
    assert "https://slickdeals.net/f/999" in links


def test_low_value_part_page_is_noindex(monkeypatch):
    monkeypatch.setattr(
        app_module, "_part_is_indexable",
        lambda cat, name, region: False,
    )
    page = app.test_client().get("/part/gpu/intel-arc-b580")
    assert page.status_code == 200
    assert 'content="noindex, follow"' in page.get_data(as_text=True)


def test_price_history_uses_category_key(monkeypatch):
    monkeypatch.setattr(cache, "_load_history", lambda region: [
        {"ts": 1, "prices": {"gpus": {"Test GPU": 100}}},
        {"ts": 2, "prices": {"gpus": {"Test GPU": 90}}},
    ])
    assert cache.get_price_history("gpu", "Test GPU") == [
        {"ts": 1, "price": 100}, {"ts": 2, "price": 90}
    ]


def test_part_slug_is_stable():
    assert app_module.part_slug("AMD Ryzen 7 9800X3D") == "amd-ryzen-7-9800x3d"
    assert app_module.part_slug("Intel Arc B580") == "intel-arc-b580"
    assert app_module.part_slug("A" * 100 + "\ud800").startswith("a" * 72)


def test_deal_price_parser_skips_savings():
    assert app_module._parse_price("Save $20 on this $99.99 GPU") == 99.99
    assert app_module._parse_price("$20 off $99.99 monitor") == 99.99
    assert app_module._parse_price("Was $129.99, now $99.99") == 99.99
    assert app_module._parse_price("$99.99 (was $129.99)") == 99.99


def test_price_parser_ignores_gift_cards_and_msrp():
    assert app_module._parse_price("Corsair RM850x PSU + $50 gift card") is None
    assert app_module._parse_price("Get a $50 gift card with $500 purchase") is None
    assert app_module._parse_price("Save $300 on this $1,499 HP Omen Gaming Desktop PC") == 1499
    assert app_module._parse_price("$99.99 (was $129.99)") == 99.99


def test_price_parser_handles_original_from_coupon_and_ranges():
    assert app_module._parse_price(
        "Anker USB C Charger original $17.99 now $9.99 44% off"
    ) == 9.99
    assert app_module._parse_price("Logitech MX Master 3S From $56.87") is None
    assert app_module._parse_price("Widget starting at $79.99") is None
    assert app_module._parse_price("Save $20 with coupon, now $79.99") == 79.99
    assert app_module._parse_price("Widget $49.99 - $79.99") is None
    assert app_module._parse_price("Was $129.99, now $99.99") == 99.99


def test_woot_daily_deals_roundup_is_not_ram():
    exact = (
        "Woot! Daily Deals: Up to 65% off SanDisk Memory, Home Favorites, "
        "Tech, Tools &amp; More"
    )
    priced = (
        "Woot! Daily Deals: Up to 65% off SanDisk Memory, Home Favorites, "
        "Tech, Tools & More - from $19.99"
    )
    capacity = (
        "Woot! Daily Deals: Up to 1TB SanDisk Memory, Home Favorites, "
        "Tech, Tools & More"
    )
    for title in (
        exact,
        exact.replace("&amp;", "&"),
        "Woot! Daily Deals: SanDisk Memory and More",
        "Woot! Daily Deals: SanDisk Memory, Tech & More",
        priced,
        capacity,
    ):
        assert app_module._is_known_non_pc_deal(title), title
        assert app_module._deal_category(title) == "other", title
        deal = {"title": title, "cat": "memory"}
        app_module._correct_deal_category(deal)
        assert deal["cat"] == "other", title

    specific_home = (
        "Woot! Home Favorites: Corsair Vengeance 32GB DDR5 Desktop Memory $89.99"
    )
    assert not app_module._is_known_non_pc_deal(specific_home)
    assert app_module._deal_category(specific_home) == "memory"
    specific_ram = (
        "Woot! Daily Deals: Corsair Vengeance 32GB DDR5 Desktop Memory $89.99"
    )
    assert not app_module._is_known_non_pc_deal(specific_ram)
    assert app_module._deal_category(specific_ram) == "memory"

    specific_ssd = "Woot! Daily Deals: SanDisk 1TB Extreme Portable SSD $79.99"
    assert not app_module._is_known_non_pc_deal(specific_ssd)
    assert app_module._deal_category(specific_ssd) == "external_storage"
    drive = {"title": specific_ssd, "cat": "memory"}
    app_module._correct_deal_category(drive)
    assert drive["cat"] == "external_storage"


def test_tablets_are_not_ram_deals():
    titles = [
        'TCL TAB A1 Plus 12.2" Android Tablet 2.4K 120Hz Display '
        "6GB RAM 128GB Storage - Space Blue $189.98",
        "Amazon Alexa Tablets: 64GB 11\" 2.5K 90Hz, MediaTek 8189, "
        "8GB RAM, Android 16 $200 & More + Free S&H",
    ]
    for title in titles:
        assert app_module._is_known_non_pc_deal(title), title
        assert app_module._deal_category(title) == "other", title
        deal = {"title": title, "cat": "memory"}
        app_module._correct_deal_category(deal)
        assert deal["cat"] == "other", title
    wacom = "Wacom Intuos Pro Graphics Tablet"
    assert not app_module._is_known_non_pc_deal(wacom)
    assert app_module._is_pc_part(wacom)
    assert app_module._deal_category(wacom) == "mouse"


def test_nitro_gpu_is_a_pc_part():
    gpu = "SAPPHIRE NITRO+ Radeon RX 9070 XT Graphics Card 11348-01-20G"
    assert app_module._is_pc_part(gpu)
    assert app_module._deal_category(gpu) == "gpu"
    assert not app_module._is_pc_part("Nitro 5 AN515-58-50LB 15.6\" 144Hz")
    assert app_module._deal_category("Acer Nitro V 15 Gaming Laptop") == "prebuilt"


def test_more_non_pc_products_are_filtered():
    titles = [
        'Moleskine 5"x8.25" Softcover 18-Month Weekly Planner Notebook (208-Pages) $15',
        "Digital Calendar with Touch Screen for wall, 10.1 Inch Smart WiFi "
        "Electronic Calendar & Chore Chart $39.99",
        "4-Pk Amazon Basics WiFi Smart Plugs (Matter-Compatible) $17.85",
        "Yamaha NS-AW190WH 2-Way Indoor/Outdoor Speakers (Pair, White) $81.25",
        "MYATOTO CB4B Wireless CarPlay & Android Auto AI Box Adapter $54.99",
    ]
    for title in titles:
        assert app_module._is_known_non_pc_deal(title), title
        assert app_module._deal_category(title) == "other", title
        deal = {"title": title, "cat": "prebuilt"}
        app_module._correct_deal_category(deal)
        assert deal["cat"] == "other", title

    assert not app_module._is_known_non_pc_deal(
        "Amazon Basics Stereo 2.0 Computer Speakers (Black) $14.68"
    )
    assert app_module._deal_category(
        "Amazon Basics Stereo 2.0 Computer Speakers (Black) $14.68"
    ) == "speakers"


def test_deal_accessories_are_not_pc_parts():
    assert app_module._deal_category("SanDisk Extreme 128GB microSDXC Memory Card") == "other"
    assert app_module._deal_category("Piano Keyboard 88 Keys") == "other"
    assert app_module._deal_category("CNC Router Machine 3 Axis") == "other"
    assert app_module._deal_category("Monitor Stand for 27 inch Display") == "other"


def test_funko_and_vinyl_figures_are_filtered_from_deals():
    titles = [
        "Funko Pop! Moments Mandalorian & Grogu w/ Polar Mouse Droid Vinyl Figure $10.50",
        "Funko Pop! Movies: Dune - Paul Atreides",
        "POP! Vinyl figure Marvel Spider-Man",
        "Collectible Figure DC Batman",
    ]
    for title in titles:
        assert app_module._is_known_non_pc_deal(title), title
        assert not app_module._is_pc_part(title), title
        assert app_module._deal_category(title) == "other", title


def test_apple_products_are_filtered_from_deals():
    titles = [
        'Apple MacBook Pro M6 14" Laptop w/ 24GB RAM for $1,949 in cart',
        '15.3" Apple MacBook Air (Starlight, 2026): M5 10-Core Chip',
        'MacBook Pro 14" M4 Pro',
        "Apple Mac mini M4 desktop",
        'Apple iMac 24" M4 all-in-one',
        "Apple iPad Air 11-inch",
        "Apple iPhone 17 Pro",
        "Apple AirPods Pro 3",
        "Apple Watch Series 11",
        "Apple Mac Studio M4 Max",
    ]
    for title in titles:
        assert app_module._is_known_non_pc_deal(title), title
        assert not app_module._is_pc_part(title), title
        assert app_module._deal_category(title) == "other", title


def test_revenue_insights_are_token_protected(monkeypatch):
    monkeypatch.setenv("RUM_TOKEN", "insights-secret")
    monkeypatch.setenv("AFFILIATE_EPC", '{"www.newegg.com": 1.5}')
    monkeypatch.setattr(app_module.analytics, "summary", lambda days: {
        "days": 7, "events": {"outbound": {"www.newegg.com": 4}},
    })
    client = app.test_client()
    assert client.get("/api/insights/revenue").status_code == 403
    response = client.get(
        "/api/insights/revenue",
        headers={"X-Insights-Token": "insights-secret"},
    )
    assert response.status_code == 200
    assert response.get_json()["estimated_revenue"] == 6.0


def test_sponsored_placement_is_labeled_and_uses_go(monkeypatch):
    monkeypatch.setenv("SPONSORED_DEAL_URL", "https://example.com/sponsored")
    monkeypatch.setenv("SPONSORED_DEAL_TITLE", "Sponsored test offer")
    html = app.test_client().get("/deals").get_data(as_text=True)
    assert "Sponsored placement" in html
    assert "Sponsored test offer" in html
    assert "Paid placement; it does not affect our rankings" in html
    assert "/go?u=https%3A%2F%2Fexample.com%2Fsponsored" in html


def test_public_data_has_edge_cache_headers():
    client = app.test_client()
    cached = client.get("/api/data/cpu?region=us&limit=1")
    assert "s-maxage=900" in cached.headers.get("Cache-Control", "")
    uncached = client.get("/api/data/cpu?limit=1")
    assert "s-maxage" not in uncached.headers.get("Cache-Control", "")


def test_deals_rss_feed(monkeypatch):
    monkeypatch.setattr(app_module, "fetch_deals", lambda *args, **kwargs: [{
        "title": "Test deal & save", "link": "https://example.com/deal?a=1&b=2",
        "desc": "A <good> deal", "pubDate": "2026-12-01T12:00:00+00:00",
        "price": 99.0, "cat": "cpu",
    }])
    response = app.test_client().get("/deals.rss")
    assert response.status_code == 200
    assert response.mimetype == "application/rss+xml"
    assert "Test deal &amp; save" in response.get_data(as_text=True)
    assert "https://example.com/deal?a=1&amp;b=2" in response.get_data(as_text=True)


def test_price_signal_uses_the_90_day_low(monkeypatch):
    import time
    monkeypatch.setattr(
        app_module, "get_price_history",
        lambda cat, name, region: [
            {"ts": time.time() - 86400, "price": 100.0},
            {"ts": time.time() - 3600, "price": 110.0},
        ],
    )
    near = app_module._price_signal("cpu", "Test CPU", 101, "us")
    assert near["label"] == "Near 90-day low"
    assert near["low"] == 100.0
    above = app_module._price_signal("cpu", "Test CPU", 125, "us")
    assert above["label"] == "Above 90-day low"
    assert above["low"] == 100.0
    assert app_module._price_signal("cpu", "Test CPU", None, "us") is None


def test_price_history_outlier_does_not_poison_the_90_day_low(monkeypatch):
    import time
    now = time.time()
    history = [
        {"ts": now - 86400 * 10, "price": 260.0},
        {"ts": now - 86400 * 9, "price": 1433.24},
        {"ts": now - 86400 * 8, "price": 959.99},
        {"ts": now - 86400 * 7, "price": 959.99},
        {"ts": now - 86400 * 6, "price": 959.99},
        {"ts": now - 86400 * 5, "price": 1599.0},
        {"ts": now - 86400 * 4, "price": 1489.0},
    ]
    stats = app_module._part_history_stats(history)
    assert stats["low90"] == 959.99
    assert stats["lowest"] == 959.99
    monkeypatch.setattr(
        app_module, "get_price_history", lambda cat, name, region: history
    )
    signal = app_module._price_signal("gpu", "GeForce RTX 5070 Ti", 1539.99, "us")
    assert signal["low"] == 959.99


def test_studio_and_home_theater_speakers_are_not_pc_deals():
    titles = [
        "Yamaha HS3 Powered Studio Monitors, Black (Pair) $172.49 at Amazon",
        "Sony CS Speaker, SS-CS8M2 2-Way 3-Driver Center Channel Speaker $123",
    ]
    for title in titles:
        assert app_module._is_known_non_pc_deal(title), title
        assert not app_module._is_pc_part(title), title
    assert app_module._is_pc_part("Creative Pebble V3 Computer Speakers")


def test_general_consumer_headphones_are_filtered_but_pc_headsets_remain():
    general = [
        "Beats Studio Pro Over-Ear Headphones - 40H Battery, ANC $149",
        "Beats Studio Pro Over-Ear Headphones - 40H Battery, ANC - Black | USB-C Lossless Audio $149",
        "Bose QuietComfort Ultra 2nd Gen Bluetooth Headphones $349",
        "JBL Tune Flex Bluetooth True Wireless Active Noise Cancelling Earbuds $39.95",
        "Nothing Ear 40.5H Playtime Bluetooth Wireless Earbuds $69",
        "Sennheiser HD 600 Audiophile Open-Back Dynamic Wired Headphones $244.95",
    ]
    for title in general:
        assert app_module._is_known_non_pc_deal(title), title
    pc_audio = [
        "HyperX Cloud III Wired Gaming Headset $39",
        "Pointcinco Wireless Headset, Bluetooth Headset with Mic for PC $17.99",
        "ASUS ROG Delta II Wireless Gaming Headset with Detachable Mic $144.99",
        "Valorise 7.1 USB Bluetooth Wireless 5.4 Gaming Headphones $35.99",
    ]
    for title in pc_audio:
        assert not app_module._is_known_non_pc_deal(title), title
        assert app_module._is_pc_part(title), title


def test_phone_monitors_cables_and_sports_audio_are_not_pc_deals():
    titles = [
        "Vamvo 4K Magnetic MagSafe Portable Selfie Monitor Screen with Remote $29.99",
        "Plugable 3.3ft 240W 3.2 Gen 2x2 USB-C Monitor Cable $6.99",
        "Talix X7 Bluetooth 6.0 Water Resistant Open Ear Clip-On Earbuds $15.99",
        "Klipsch Nashville IP67 Portable Bluetooth 5.3 Speaker w/ 360° Audio & 24-Hour Battery",
        "Fluke Networks LIQ-Duo-IE-KIT, LinkIQ-Duo Cable, Wi-Fi, and Network Tester with Industrial Ethernet Adapter Kit and Probe",
    ]
    for title in titles:
        assert app_module._is_known_non_pc_deal(title), title
    assert app_module._is_pc_part('Dell UltraSharp U2723QE 27" 4K IPS Monitor')
    assert app_module._is_pc_part("Creative Pebble V3 Computer Speakers")
    assert app_module._is_pc_part("Samsung SSD 9100 PRO 2TB NVMe")


def test_party_speaker_and_generic_cashback_sale_are_filtered():
    party = ("$399 SAMS Club Monster GI30 Pro High Power 2000W Bluetooth "
             "Party Speaker with deep bass and RGB LED Lights")
    assert app_module._is_known_non_pc_deal(party)
    assert not app_module._is_pc_part(party)
    assert app_module._deal_category(party) == "other"
    sale = ("TP-Link, Deco, Omada Routers, Network Adapters, and Network "
            "Extenders Amazon Cashback Sale")
    assert app_module._is_known_non_pc_deal(sale)


def test_new_non_pc_deal_patterns_are_filtered():
    titles = [
        "Garmin Speed Sensor 2, Bike Sensor to Monitor Speed $39.99",
        "WIX WL10010 Oil Filter Replacement, Compatible With Chrysler, Dodge, Jeep, Ram",
        "Monitor Audio Silver Satin White 200 7G(pair) $1299",
        "Energy Speakers: 2x CF-70 Floors + CC-10 Center + CB-20 Bookshelves + C10 Sub $400",
        "Motorola Moto Edge 2022, 128GB + 6GB RAM, Unlocked",
        "50% off Ram Connect Wi-Fi PLUS $87.94",
        "JBL Go 5 Ultra-Portable IP68 Waterproof & Drop-Proof Speaker $39.95",
    ]
    for title in titles:
        assert app_module._is_known_non_pc_deal(title), title
        assert not app_module._is_pc_part(title), title
    for title in (
        "Creative Pebble V3 Computer Speakers",
        'Dell UltraSharp U2723QE 27" 4K IPS Monitor',
        "JBL Quantum 100M2 Wired Gaming Headset",
        "Corsair Vengeance 32GB DDR5 Desktop Memory",
    ):
        assert not app_module._is_known_non_pc_deal(title), title


def test_usb_wifi_adapter_is_network_not_a_prebuilt():
    title = ("$14.99: D-Link AX1800 USB WiFi 6 Adapter, Wireless Upgrade "
             "for Desktop, Laptop, PC at Amazon")
    assert not app_module._is_complete_system(title)
    assert app_module._is_pc_part(title)
    assert app_module._deal_category(title) == "network"
    deal = {"title": title, "cat": "prebuilt"}
    app_module._correct_deal_category(deal)
    assert deal["cat"] == "network"
    assert app_module._deal_category("Amazon eero 6 Mesh Wi-Fi 6 Router (1-Pack) $54.99") == "router"


def test_generic_select_savings_promos_are_not_product_deals():
    title = "Save up to 25% on select eero mesh WiFi Systems Bestbuy.com"
    assert app_module._is_known_non_pc_deal(title)
    assert not app_module._is_pc_part(title)
    # A specific router deal must still pass.
    specific = "Amazon eero 6 Mesh Wi-Fi 6 Router (1-Pack) $54.99 + Free Shipping"
    assert app_module._is_pc_part(specific)
    assert app_module._deal_category(specific) == "router"


def test_hidden_camera_and_commercial_signage_are_not_pc_deals():
    titles = [
        "Kestanlora WiFi HD 1080P Hidden Camera Smoke Detector - $30 after coupon",
        "LG 55VL5PJ-A 500 nit HDMI/DP/DVI-D/USB/ RS232C/ RJ45/ Audio/IR Monitor",
    ]
    for title in titles:
        assert app_module._is_known_non_pc_deal(title), title
        assert not app_module._is_pc_part(title), title
        assert app_module._deal_category(title) == "other", title
    # A normal consumer monitor and a network adapter must still pass.
    assert app_module._is_pc_part('Dell UltraSharp U2723QE 27" 4K IPS Monitor')
    assert app_module._is_pc_part(
        "TP-Link AXE5400 Wi-Fi 6E USB Adapter"
    )


def test_air_dusters_are_not_pc_parts():
    title = (
        "WOLFBOX MF60 Compressed Air Duster, 110000RPM Cordless Electric "
        "Air Duster with 5 Nozzles, 3-Speed Rechargeable Air Blower for "
        "Computer, Keyboard, PC, Car, Home Cleaning"
    )
    assert app_module._is_known_non_pc_deal(title)
    assert not app_module._is_pc_part(title)
    assert app_module._deal_category(title) == "other"
    assert app_module._is_pc_part("Corsair K70 RGB Mechanical Gaming Keyboard")


def test_galaxy_book_laptop_is_prebuilt_not_storage():
    title = (
        'Samsung Galaxy Book4 Edge: 14" 2.8K AMOLED 120Hz Touch, '
        "X1E-80-100, 16GB LPDDR5, 512GB SSD $699.99"
    )
    assert app_module._is_complete_system(title)
    assert app_module._deal_category(title) == "prebuilt"
    assert not app_module._is_known_non_pc_deal(title)


def test_laptop_docks_and_sports_headphones_are_not_pc_deals():
    titles = [
        "Ugreen 11-in-1 Dual Monitor 4K 120Hz USB4 Docking Station $74.99",
        "$37.49: Belkin Connect 11-in-1 USB-C Pro Dock with Triple Monitor Support 100W PD & 2.5Gbps Ethernet at Woot!",
        "$22.49: HyperDrive 7-in-1 USB-C & Thunderbolt 4 Dual Monitor Dock 4K@60Hz at Woot!",
        "Vlop Bone Conduction IPX8 Bluetooth 6.0 Swimming Headphones with 32GB MP3 Storage $43.34",
        "Vlop VP01 IPX8 Waterproof Open-Ear Bone & Air Conduction Headphones $43.34",
        "Klke Z3 Open-Ear Bone Conduction Sports Headphones with Rear Safety Light $18.89",
    ]
    for title in titles:
        assert app_module._is_known_non_pc_deal(title), title
    assert app_module._is_pc_part('Dell UltraSharp U2723QE 27" 4K IPS Monitor')
    assert app_module._is_pc_part("Corsair K70 RGB Mechanical Gaming Keyboard")


def test_makeup_and_cosmetics_are_not_pc_deals():
    title = (
        "Color Nymph Girls' All-in-One Makeup Kit w/ 24-Color Eyeshadow, "
        "Blush, Highlighter & Lip Gloss"
    )
    assert app_module._is_known_non_pc_deal(title)
    assert not app_module._is_pc_part(title)
    assert app_module._deal_category(title) == "other"
    # A genuine PC product must still pass.
    assert app_module._is_pc_part("AMD Ryzen 7 9800X3D 8-Core Desktop CPU")


def test_commercial_signage_is_not_a_consumer_monitor():
    title = (
        "JIYANG 55 Inch 4K Indoor Digital Signage Floor Standing "
        "Digital Kiosks LCD Totem Monitor"
    )
    assert app_module._is_known_non_pc_deal(title)
    assert not app_module._is_pc_part(title)
    assert app_module._deal_category(title) == "other"
    # A real consumer monitor must still pass.
    consumer = 'Dell UltraSharp U2723QE 27" 4K IPS Monitor'
    assert app_module._is_pc_part(consumer)
    assert app_module._deal_category(consumer) == "monitor"


def test_laptop_power_banks_are_not_prebuilts():
    titles = [
        "20000mAh TALIX Laptop Power Bank w/ 190W Output & Retractable Cable",
        "Anker 737 Power Bank 24000mAh 140W Portable Charger",
    ]
    for title in titles:
        assert app_module._is_known_non_pc_deal(title), title
        assert not app_module._is_pc_part(title), title
        assert app_module._deal_category(title) == "other", title


def test_workstation_and_server_cpus_are_filtered_from_deals():
    titles = [
        "AMD Ryzen Threadripper PRO 5955WX 16-Core 32-Thread Desktop CPU Processor",
        "AMD Ryzen Threadripper 7970X 32-Core HEDT Processor",
        "AMD EPYC 7763 64-Core Server Processor",
        "Intel Xeon W-2295 18-Core Workstation CPU",
        "AMD Opteron 6386 SE 16-Core Processor",
    ]
    for title in titles:
        assert app_module._is_known_non_pc_deal(title), title
        assert not app_module._is_pc_part(title), title
        assert app_module._deal_category(title) == "other", title
    assert app_module._is_pc_part(
        "AMD Ryzen 7 9800X3D 8-Core Desktop CPU Processor"
    )
    assert app_module._deal_category(
        "AMD Ryzen 7 9800X3D 8-Core Desktop CPU Processor"
    ) == "cpu"


def test_household_and_console_items_are_filtered_from_deals():
    titles = [
        'Bonroam 20" Hardside Carry On Luggage Suitcase Set with Laptop Tote Bag $59.99',
        "Samsung 30 in. 5 Burner Freestanding Gas Range with WiFi $659.99",
        "Milwaukee M18 TOP-OFF 175W Power Supply Starter Kit $209",
        "Wegrower Portable Electronic Roll-Up Drum Kit with Built-In Speakers $28.48",
        "JBL 6.5-inch 2-Way Component Car Speakers (Pair) $124.99",
        "Fosi Audio Headphones or Desktop CD Player",
        "Hyperkin Joy-Track Duo Mouse Grips for Nintendo Switch 2 Joy-Con $2.39",
        "Mouse: P.I. For Hire (PS5) $19.99",
        "Baskbed Memory Foam Cooling Pillows (2-Pack) $32.49",
        "AI Kids Digital Camera w/ WiFi and 32GB Card $29.99",
        "Shark All-in-One Steam & Scrub Mop $119.99",
        "Canon MegaTank G3270 All-in-One Inkjet Printer $144",
        "Refoss EM16P Smart Home Energy Monitor with Circuit Sensors $151.98",
    ]
    for title in titles:
        assert app_module._is_known_non_pc_deal(title), title
        assert not app_module._is_pc_part(title), title
        assert app_module._deal_category(title) == "other", title

    # PC accessories that mention console compatibility must stay.
    assert not app_module._is_known_non_pc_deal(
        "ReliGow Wireless Gaming Headset with Charging Station for PC, PS4, PS5, Xbox"
    )
    assert not app_module._is_known_non_pc_deal(
        "WD_Black 6TB P10 Game Drive, Works with PlayStation, Xbox, & PC"
    )


def test_complete_systems_are_categorized_as_prebuilts():
    titles = [
        "CyberPower PC, Intel Core Ultra 9 285, RTX 5070 Ti 16GB, 32GB DDR5, 2TB SSD",
        "IdeaCentre Tower 8L: i5-14400, 16GB DDR5, 512GB SSD $535.88",
        'HP OmniBook 3 14 inch Next Gen AI PC, 2K OLED Display, Snapdragon X',
        'ASUS VivoBook S16: 16" FHD+ OLED 120Hz Touch, Ryzen AI 9 465',
        'MSI Crosshair 16: 16" QHD+ IPS 240Hz, i9-14900HX, RTX 5070',
    ]
    for title in titles:
        assert app_module._deal_category(title) == "prebuilt", title


def test_deal_part_matching_respects_the_deal_category():
    index = app_module._deal_part_index("us")
    cooler = app_module._match_deal_part(
        {"title": "Noctua NH-D15 CPU Cooler for AMD Ryzen 7 9800X3D",
         "cat": "cooler"}, index)
    assert not cooler or cooler["cat"] != "cpu"
    combo = app_module._match_deal_part(
        {"title": "AMD Ryzen 7 9800X3D + MSI MAG B650 Tomahawk Motherboard Combo",
         "cat": "motherboard"}, index)
    assert not combo or combo["cat"] != "cpu"


def test_deal_part_matching():
    index = app_module._deal_part_index("us")
    match = app_module._match_deal_part({"title": "GeForce RTX 5070 Ti graphics card"}, index)
    assert match and match["cat"] == "gpu"
    assert match["slug"]


def test_rate_limiter():
    app_module._RATE_BUCKETS.clear()
    with app.test_request_context("/api/data/gpu",
                                  headers={"True-Client-IP": "203.0.113.9"}):
        for _ in range(3):
            assert app_module._rate_limited("unit", 3) == 0
        assert app_module._rate_limited("unit", 3) > 0
    app_module._RATE_BUCKETS.clear()


def test_rate_limiter_ignores_spoofed_xff():
    app_module._RATE_BUCKETS.clear()
    with app.test_request_context("/api/data/gpu", headers={
            "True-Client-IP": "203.0.113.9",
            "X-Forwarded-For": "198.51.100.1"}):
        for _ in range(3):
            assert app_module._rate_limited("spoof", 3) == 0
        assert app_module._rate_limited("spoof", 3) > 0
    with app.test_request_context("/api/data/gpu", headers={
            "True-Client-IP": "203.0.113.9",
            "X-Forwarded-For": "192.0.2.55"}):
        assert app_module._rate_limited("spoof", 3) > 0
    app_module._RATE_BUCKETS.clear()


def test_rate_limiter_bucket_cap(monkeypatch):
    monkeypatch.setattr(app_module, "RATE_BUCKETS_MAX", 2)
    app_module._RATE_BUCKETS.clear()
    for ip in ("203.0.113.1", "203.0.113.2", "203.0.113.3"):
        with app.test_request_context("/api/data/gpu", headers={
                "True-Client-IP": ip, "CF-Ray": "test-ray"},
                environ_base={"REMOTE_ADDR": "104.16.0.1"}):
            assert app_module._rate_limited("cap", 1) == 0
    assert len(app_module._RATE_BUCKETS) == 2
    keys = list(app_module._RATE_BUCKETS)
    assert keys[0][1] == "203.0.113.2"
    assert keys[-1][1] == "203.0.113.3"
    app_module._RATE_BUCKETS.clear()


def test_client_ip_validation_and_fallback():
    with app.test_request_context("/", headers={
            "True-Client-IP": "203.0.113.7", "CF-Ray": "test-ray"},
            environ_base={"REMOTE_ADDR": "104.16.0.1"}):
        assert app_module._client_ip() == "203.0.113.7"
    with app.test_request_context("/", headers={
            "CF-Connecting-IP": "203.0.113.8",
            "True-Client-IP": "203.0.113.7", "CF-Ray": "test-ray"},
            environ_base={"REMOTE_ADDR": "104.16.0.1"}):
        assert app_module._client_ip() == "203.0.113.8"
    # A direct caller forging CF-Ray/CF-Connecting-IP is not trusted.
    with app.test_request_context("/", headers={
            "CF-Connecting-IP": "203.0.113.8", "True-Client-IP": "203.0.113.7",
            "CF-Ray": "test-ray"},
            environ_base={"REMOTE_ADDR": "192.0.2.7"}):
        assert app_module._client_ip() == "192.0.2.7"
    with app.test_request_context("/", headers={"True-Client-IP": "not-an-ip"},
                                  environ_base={"REMOTE_ADDR": "192.0.2.7"}):
        assert app_module._client_ip() == "192.0.2.7"
    with app.test_request_context("/", headers={"X-Forwarded-For": "203.0.113.99"},
                                  environ_base={"REMOTE_ADDR": "192.0.2.7"}):
        assert app_module._client_ip() == "192.0.2.7"
    # Without the Cloudflare proxy marker, spoofed forwarding headers are ignored.
    with app.test_request_context("/", headers={"CF-Connecting-IP": "203.0.113.9"},
                                  environ_base={"REMOTE_ADDR": "192.0.2.7"}):
        assert app_module._client_ip() == "192.0.2.7"


def test_alerts_are_disabled_and_cron_is_protected(monkeypatch):
    monkeypatch.delenv("ALERTS_ENABLED", raising=False)
    monkeypatch.delenv("ALERT_CRON_TOKEN", raising=False)
    monkeypatch.setattr(app_module.alert_store.upstash, "configured", lambda: False)
    c = app.test_client()
    response = c.post("/api/alerts", json={"email": "a@example.com", "cat": "gpu",
                                           "name": "Intel Arc B580", "target": 200,
                                           "consent": True})
    assert response.status_code == 503
    assert c.post("/api/alerts/run").status_code == 403
    confirm = c.get("/alerts/confirm?token=missing")
    assert confirm.status_code == 404
    assert confirm.headers["Cache-Control"] == "no-store"
    assert confirm.headers["X-Robots-Tag"] == "noindex"
    assert c.get("/alerts/unsubscribe?token=missing").status_code == 404


def test_alert_links_do_not_change_state_on_get(monkeypatch, tmp_path):
    import alerts
    app_module._RATE_BUCKETS.clear()
    monkeypatch.setattr(alerts, "STORE_FILE", str(tmp_path / "alerts.json"))
    monkeypatch.setattr(alerts.upstash, "configured", lambda: False)
    monkeypatch.setattr(
        alerts, "_send_confirmation", lambda record, base_url: (True, "")
    )
    assert alerts.subscribe(
        "user@example.com", "gpu", "Intel Arc B580", 200, "us",
        "intel-arc-b580", "https://example.test",
    )[0]
    token = alerts._load_all()[0]["token"]
    client = app.test_client()

    pending = client.get("/alerts/confirm?token=" + token)
    assert pending.status_code == 200
    html = pending.get_data(as_text=True)
    assert "Confirm alert" in html and token in html
    assert alerts.lookup(token)["confirmed"] is False

    done = client.post("/alerts/confirm", data={"token": token})
    assert done.status_code == 200
    assert alerts.lookup(token)["confirmed"] is True

    pending = client.get("/alerts/unsubscribe?token=" + token)
    assert pending.status_code == 200
    html = pending.get_data(as_text=True)
    assert "Unsubscribe" in html and token in html
    assert alerts.lookup(token) is not None

    done = client.post(
        "/alerts/unsubscribe?token=" + token,
        data={"List-Unsubscribe": "One-Click"},
    )
    assert done.status_code == 200
    assert alerts.lookup(token) is None


def test_resend_webhook_verifies_signature_and_suppresses(monkeypatch, tmp_path, caplog):
    import base64
    import hashlib
    import hmac
    import logging
    import time
    import alerts
    import accounts
    import newsletter

    caplog.set_level(logging.WARNING, logger="pcparts.app")
    _configure_resend = str(tmp_path / "alerts.json")
    monkeypatch.setattr(alerts, "STORE_FILE", _configure_resend)
    monkeypatch.setattr(alerts.upstash, "configured", lambda: False)
    monkeypatch.setattr(newsletter, "suppress", lambda email, persist=True: True)
    monkeypatch.setattr(accounts, "suppress", lambda email, persist=True: True)
    key = b"test-webhook-secret"
    monkeypatch.setenv(
        "RESEND_WEBHOOK_SECRET",
        "whsec_" + base64.b64encode(key).decode("ascii"),
    )
    body = b'{"type":"email.bounced","data":{"to":["user@example.com"]}}'
    stamp = str(int(time.time()))
    message_id = "msg_1"
    signature = base64.b64encode(
        hmac.new(key, f"{message_id}.{stamp}.".encode("utf-8") + body,
                 hashlib.sha256).digest()
    ).decode("ascii")
    client = app.test_client()
    bad = client.post(
        "/api/resend-webhook", data=body,
        headers={"svix-id": message_id, "svix-timestamp": stamp,
                 "svix-signature": "v1,bad"},
    )
    assert bad.status_code == 403
    good = client.post(
        "/api/resend-webhook", data=body,
        headers={"svix-id": message_id, "svix-timestamp": stamp,
                 "svix-signature": "v1," + signature},
    )
    assert good.status_code == 204
    assert alerts.is_suppressed("user@example.com")
    assert "user@example.com" not in caplog.text
    assert "suppressed address=" in caplog.text


def test_resend_webhook_retries_when_suppression_store_fails(monkeypatch):
    import accounts
    import alerts
    import newsletter

    monkeypatch.setenv("RESEND_WEBHOOK_SECRET", "whsec_test")
    monkeypatch.setattr(app_module, "_resend_signature_ok", lambda raw: True)
    monkeypatch.setattr(
        alerts, "suppress", lambda email, reason="bounce": None
    )
    monkeypatch.setattr(newsletter, "suppress", lambda email, persist=True: True)
    monkeypatch.setattr(accounts, "suppress", lambda email, persist=True: True)
    response = app.test_client().post(
        "/api/resend-webhook",
        json={"type": "email.bounced", "data": {"to": ["x@example.com"]}},
    )
    assert response.status_code == 503


def test_alert_manage_page_updates_and_unsubscribes(monkeypatch, tmp_path):
    import alerts
    monkeypatch.setenv("SITE_URL", "https://example.test")
    app_module._RATE_BUCKETS.clear()
    monkeypatch.setattr(alerts, "STORE_FILE", str(tmp_path / "alerts.json"))
    monkeypatch.setattr(alerts.upstash, "configured", lambda: False)
    monkeypatch.setattr(alerts, "CONFIRMATION_COOLDOWN", 0)
    monkeypatch.setattr(alerts, "EMAIL_CONFIRMATION_COOLDOWN", 0)
    monkeypatch.setattr(
        alerts, "_send_confirmation", lambda record, base_url: (True, "")
    )
    assert alerts.subscribe(
        "user@example.com", "gpu", "Intel Arc B580", 200, "us",
        "intel-arc-b580", "https://example.test",
    )[0]
    token = alerts._load_all()[0]["token"]
    client = app.test_client()

    page = client.get("/alerts/manage?token=" + token)
    assert page.status_code == 200
    assert "Manage your price alert" in page.get_data(as_text=True)

    changed = client.post(
        "/alerts/manage", data={"token": token, "action": "update", "target": "250"}
    )
    assert changed.status_code == 200
    record = alerts._load_all()[0]
    assert record["target"] == 250 and record["confirmed"] is False
    new_token = record["token"]

    removed = client.post(
        "/alerts/manage",
        data={"token": new_token, "action": "unsubscribe"},
    )
    assert removed.status_code == 200
    assert alerts._load_all() == []


def test_alert_store_double_opt_in(monkeypatch, tmp_path):
    import alerts
    monkeypatch.setattr(alerts, "STORE_FILE", str(tmp_path / "alerts.json"))
    monkeypatch.setattr(alerts.upstash, "configured", lambda: False)
    monkeypatch.setattr(alerts, "_send_confirmation", lambda record, base_url: (True, ""))
    ok, message = alerts.subscribe("user@example.com", "gpu", "Intel Arc B580", 200, "us",
                                   "intel-arc-b580", "https://example.test")
    assert ok
    records = alerts._load_all()
    assert len(records) == 1 and not records[0]["confirmed"]
    record = alerts.confirm(records[0]["token"])
    assert record and record["confirmed"]
    assert alerts.unsubscribe(record["token"])
    assert alerts._load_all() == []


def test_alert_subscription_uses_the_requested_region(monkeypatch):
    monkeypatch.setenv("SITE_URL", "https://example.test")
    uk = app_module.get_data(region="uk") or {}
    row = next(r for r in uk.get("cpus", []) if r.get("name"))
    captured = {}

    def fake_subscribe(email, cat, name, target, region, slug, base_url):
        captured["region"] = region
        return True, "ok"

    app_module._RATE_BUCKETS.clear()
    monkeypatch.setattr(app_module.alert_store, "enabled", lambda: True)
    monkeypatch.setattr(app_module.alert_store, "subscribe", fake_subscribe)
    response = app.test_client().post("/api/alerts", json={
        "email": "user@example.com",
        "cat": "cpu",
        "name": row["name"],
        "target": 100,
        "consent": True,
        "region": "uk",
    })
    assert response.status_code == 200
    assert captured["region"] == "uk"


def test_part_alert_form_appears_when_configured(monkeypatch):
    import alerts
    monkeypatch.setenv("ALERTS_ENABLED", "1")
    monkeypatch.setattr(alerts, "RESEND_KEY", "test-key")
    monkeypatch.setattr(alerts, "FROM_EMAIL", "alerts@example.test")
    c = app.test_client()
    html = c.get("/part/gpu/intel-arc-b580").get_data(as_text=True)
    assert 'id="alertForm"' in html
    assert "Send confirmation email" in html


def test_history_loads_newest_gzip(monkeypatch, tmp_path):
    import gzip, json, os
    plain = tmp_path / "history.json"
    packed = tmp_path / "history.json.gz"
    plain.write_text(json.dumps([{"ts": 1, "prices": {}}]), encoding="utf-8")
    with gzip.open(packed, "wt", encoding="utf-8") as handle:
        json.dump([{"ts": 1, "prices": {}}, {"ts": 2, "prices": {}}], handle)
    try:
        os.utime(plain, (1, 1))
        os.utime(packed, (2, 2))
    except OSError:
        pass
    monkeypatch.setattr(cache, "_history_path", lambda region="us": str(plain))
    assert len(cache._load_history("us")) == 2