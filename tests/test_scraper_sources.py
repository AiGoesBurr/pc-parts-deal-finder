import asyncio
import json
import sys
import types

import pytest
from bs4 import BeautifulSoup

import app as app_module
from scripts import refresh_data, reverse_api_discover
from scrapers import passmark, pcpp, techpowerup


class FakeResponse:
    def __init__(self, body=b"", status=200, headers=None, json_data=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.content = body
        self.text = body.decode("utf-8", errors="replace")
        self.status_code = status
        self.headers = headers or {}
        self.encoding = "utf-8"
        self._json = json_data
        self.closed = False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, size):
        for index in range(0, len(self.content), size):
            yield self.content[index:index + size]

    def json(self):
        if self._json is not None:
            return self._json
        return json.loads(self.text)

    def close(self):
        self.closed = True


# PassMark: structured chart parser, legacy fallback, bounded retry fetch.
def test_passmark_parses_structured_chartlist():
    html = """<html><body><ul class="chartlist">
      <li><a href="gpu.php?id=1">
        <span class="prdname">GeForce RTX 5070</span>
        <div><span class="index">(75%)</span></div>
        <span class="count">25,000</span>
        <span class="price-neww">499.99*</span>
      </a></li>
      <li><a>
        <span class="prdname">Radeon RX 9070</span>
        <span class="count">24,000</span>
        <span class="price-neww">NA</span>
      </a></li>
    </ul></body></html>"""
    rows = passmark._parse_chartlist(
        BeautifulSoup(html, "html.parser"), "https://example.test/gpus"
    )
    assert len(rows) == 2
    assert rows[0]["name"] == "GeForce RTX 5070"
    assert rows[0]["brand"] == "NVIDIA"
    assert rows[0]["score"] == 25000.0
    assert rows[0]["price"] == 499.99
    assert rows[0]["percent"] == "(75%)"
    assert rows[1]["brand"] == "AMD"
    assert rows[1]["price"] is None


def test_passmark_legacy_line_parser_still_works():
    rows = passmark._parse_legacy_lines(
        ["Videocard", "Average G3D Mark", "GeForce RTX 4070", "(65%)", "20,000", "549.99*"],
        "https://example.test/legacy",
    )
    assert rows[0]["name"] == "GeForce RTX 4070"
    assert rows[0]["score"] == 20000.0
    assert rows[0]["price"] == 549.99


def test_passmark_cpu_rows_carry_scrape_timestamp(monkeypatch):
    html = """<html><body><table>
      <tr><th>CPU Name</th><th>CPU Mark</th><th>Rank</th><th>CPU Value</th><th>Price</th></tr>
      <tr><td>AMD Ryzen 7 9800X3D</td><td>36,000</td><td>392</td><td>81.08</td><td>$444.00</td></tr>
      <tr><td>AMD Ryzen 9 7950X3D</td><td>30,000</td><td>174</td><td>72.86</td><td>$411.72</td></tr>
    </table></body></html>"""
    monkeypatch.setattr(passmark, "_fetch_text", lambda url: html)
    monkeypatch.setattr(passmark.time, "sleep", lambda *_: None)
    rows = passmark.scrape_cpus()
    assert len(rows) == 2
    assert all(row.get("price_updated") for row in rows)
    assert rows[0]["price"] == 444.0


def test_passmark_fetch_retries_transient_failure(monkeypatch):
    calls = []

    def fake_get(url, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise RuntimeError("temporary 404")
        return FakeResponse("<html>ok</html>")

    monkeypatch.setattr(passmark.requests, "get", fake_get)
    monkeypatch.setattr(passmark.time, "sleep", lambda *_: None)
    assert passmark._fetch_text("https://example.test") == "<html>ok</html>"
    assert len(calls) == 2
    assert calls[0]["stream"] is True
    assert calls[0]["timeout"] == 90


# PCPartPicker: safe bounded mirror fetcher replacing the unbounded aiohttp path.
def test_pcpp_safe_mirror_fetch_validates_body_and_caps_size(monkeypatch):
    calls = {}
    body = b'<html><body>\n[{"brand": "A"}]\n</body></html>'

    def fake_get(url, **kwargs):
        calls["url"] = url
        calls["kwargs"] = kwargs
        return FakeResponse(body)

    monkeypatch.setattr(pcpp.requests, "get", fake_get)
    text = pcpp._fetch_mirror_text("https://example.test/us/memory")
    assert '[{"brand": "A"}]' in text
    assert calls["url"].endswith("/us/memory")
    assert calls["kwargs"]["stream"] is True
    assert calls["kwargs"]["timeout"] == pcpp.MIRROR_TIMEOUT

    monkeypatch.setattr(
        pcpp.requests, "get",
        lambda *a, **k: FakeResponse(b"<html><body>not json</body></html>"),
    )
    with pytest.raises(pcpp.MirrorFetchError):
        pcpp._fetch_mirror_text("https://example.test/us/memory")

    oversized = FakeResponse(
        b"<html><body>[]</body></html>",
        headers={"Content-Length": str(pcpp.MIRROR_MAX_BYTES + 1)},
    )
    monkeypatch.setattr(pcpp.requests, "get", lambda *a, **k: oversized)
    with pytest.raises(ValueError, match="exceeds"):
        pcpp._fetch_mirror_text("https://example.test/us/memory")


def test_pcpp_safe_mirror_scraper_retrieve(monkeypatch):
    scraper = pcpp._SafeMirrorScraper("us")
    monkeypatch.setattr(
        pcpp, "_fetch_mirror_text", lambda url: "TEXT:" + url
    )
    result = asyncio.run(scraper.retrieve(["memory", "video-card"]))
    assert result == {
        "memory": "TEXT:" + pcpp.MIRROR_BASE_URL + "us/memory",
        "video-card": "TEXT:" + pcpp.MIRROR_BASE_URL + "us/video-card",
    }
    assert isinstance(pcpp._api("us")._handler.scraper, pcpp._SafeMirrorScraper)

    def boom(url):
        raise RuntimeError("404")

    monkeypatch.setattr(pcpp, "_fetch_mirror_text", boom)
    with pytest.raises(pcpp.MirrorFetchError, match="memory"):
        asyncio.run(scraper.retrieve(["memory"]))


# TechPowerUp: detect bot-check page, parse headers by name, merge snapshot.
def test_techpowerup_detects_bot_check(monkeypatch):
    assert techpowerup.is_bot_check_page(
        "<h1>Automated bot check in progress</h1><div id='drag-captcha'>"
    )
    assert not techpowerup.is_bot_check_page("<table>CPU database</table>")
    monkeypatch.setattr(
        techpowerup.requests, "get",
        lambda *a, **k: FakeResponse(
            b"<html><title>Automated bot check in progress</title></html>"
        ),
    )
    with pytest.raises(RuntimeError, match="bot check"):
        techpowerup.scrape_cpu_cores()


def test_techpowerup_parses_columns_by_header(monkeypatch):
    html = b"""<html><body><table>
      <tr><th>Name</th><th>TDP</th><th>Socket</th><th>Cores</th><th>Clock</th></tr>
      <tr><td>Ryzen Test</td><td>65 W</td><td>Socket AM5</td><td>8 / 16</td><td>4 GHz</td></tr>
      <tr><td>Bad Row</td><td>abc</td><td></td><td></td><td></td></tr>
    </table></body></html>"""
    monkeypatch.setattr(
        techpowerup.requests, "get", lambda *a, **k: FakeResponse(html)
    )
    assert techpowerup.scrape_cpu_cores() == [{
        "name": "Ryzen Test", "cores": 8, "threads": 16,
        "socket": "Socket AM5", "tdp": 65,
    }]


def test_refresh_data_merges_cpu_core_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "cpu_cores.json"
    path.write_text(json.dumps({
        "Old CPU": {"cores": 4, "threads": 8, "socket": "Socket AM4", "tdp": 65},
        "Update CPU": {"cores": 4, "threads": 8, "socket": "Socket AM4", "tdp": 65},
    }), encoding="utf-8")
    monkeypatch.setattr(refresh_data, "_cpu_cores_path", lambda: str(path))
    items = [{
        "name": "Update CPU", "cores": 8, "threads": 16,
        "socket": "Socket AM5", "tdp": 120,
    }]
    items.extend({
        "name": f"New CPU {i}", "cores": 6, "threads": 12,
        "socket": "Socket AM4", "tdp": 65,
    } for i in range(9))
    monkeypatch.setattr(
        sys.modules[techpowerup.__name__], "scrape_cpu_cores", lambda: items
    )
    _, total, refreshed = refresh_data._refresh_cpu_cores()
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert total == 11 and refreshed == 10
    assert saved["Old CPU"]["cores"] == 4
    assert saved["Update CPU"]["cores"] == 8
    assert saved["New CPU 0"]["socket"] == "Socket AM4"

    monkeypatch.setattr(
        sys.modules[techpowerup.__name__], "scrape_cpu_cores", lambda: items[:2]
    )
    with pytest.raises(ValueError):
        refresh_data._refresh_cpu_cores()


# Micro Center: structured data attributes, challenge detection, fallback safety.
def test_microcenter_parser_uses_structured_data_attributes():
    html = """<ul>
      <li class="product_wrapper">
        <a class="image2 productClickItemV2" data-name="AMD Ryzen 7 9800X3D"
           data-price="479.99" data-category="Processors/CPUs"
           href="/product/123/ryzen"><img class="SearchResultProductImage"
           src="//images.example/x.jpg"></a>
        <span itemprop="price">Our price $479.99</span>
      </li>
      <li class="product_wrapper">
        <a class="image2 productClickItemV2" data-name="Test GeForce RTX 5070"
           data-price="499.99" data-category="Video Cards"
           href="/product/2/gpu"></a>
      </li>
    </ul>"""
    deals, seen = [], {}
    app_module._parse_microcenter_deals(
        html, deals, seen, now="2026-12-01T00:00:00+00:00"
    )
    assert len(deals) == 2
    by_title = {deal["title"]: deal for deal in deals}
    assert by_title["AMD Ryzen 7 9800X3D"]["price"] == 479.99
    assert by_title["AMD Ryzen 7 9800X3D"]["link"].startswith(
        "https://www.microcenter.com/product/123/"
    )
    assert by_title["AMD Ryzen 7 9800X3D"]["image"].startswith("https://images.example/")
    assert by_title["Test GeForce RTX 5070"]["price"] == 499.99


def test_microcenter_detects_challenge_page(monkeypatch):
    assert app_module._looks_like_bot_challenge(
        "<html><title>Just a moment...</title><body>cf-chl</body></html>"
    )
    assert not app_module._looks_like_bot_challenge(
        "<html><li class='product_wrapper'>deal</li></html>"
    )

    class FakeScraper:
        def get(self, url, **kwargs):
            return FakeResponse(b"<html><title>Just a moment...</title>cf-chl</html>")

    fake_cloudscraper = types.SimpleNamespace(
        create_scraper=lambda **kwargs: FakeScraper()
    )
    monkeypatch.setitem(sys.modules, "cloudscraper", fake_cloudscraper)
    count, error, note = app_module._fetch_microcenter_direct([], {})
    assert count == 0
    assert error and "bot-check" in error


# Deal feeds: every RSS/JSON fetch is bounded and oversized bodies fail safely.
def test_deal_feeds_reject_oversized_responses(monkeypatch):
    class HugeResponse:
        headers = {}

        def raise_for_status(self):
            return None

        def iter_content(self, size):
            for _ in range(5):
                yield b"x" * 500

        def close(self):
            return None

    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: HugeResponse())
    monkeypatch.setattr(app_module, "FEED_MAX_BYTES", 1000)
    deals, seen = [], {}
    count, error = app_module._fetch_rss_deals(
        "X", "https://example.test/rss", deals, seen
    )
    assert count == 0 and "exceeds" in error
    count, error = app_module._fetch_slickdeals_query(
        "x", deals, seen, "X", "X"
    )
    assert count == 0 and "exceeds" in error


def test_read_json_response_supports_simple_json_test_doubles():
    class JsonOnly:
        def json(self):
            return {"ok": True}

    assert app_module._read_json_response(JsonOnly()) == {"ok": True}


# reverse-api-engineer developer wrapper.
def test_reverse_api_discover_targets_and_command_builder(tmp_path):
    assert {
        "pcpartpicker", "passmark-cpu", "passmark-gpu",
        "techpowerup", "microcenter", "slickdeals",
    } <= set(reverse_api_discover.TARGETS)
    command = reverse_api_discover.build_command(
        "passmark-cpu",
        dry_run=True,
        output_dir=str(tmp_path),
        tool=["uvx", "--from", "reverse-api-engineer==0.20.0", "reverse-api-engineer"],
    )
    assert command[:4] == [
        "uvx", "--from", "reverse-api-engineer==0.20.0", "reverse-api-engineer",
    ]
    assert command[4] == "agent"
    assert "--headless" in command and "--dry-run" in command
    assert "--no-interactive" in command and "--json" in command
    assert command[-2:] == ["-o", str(tmp_path)]
    assert reverse_api_discover.main(["--list"]) == 0
    assert reverse_api_discover.main(["microcenter", "--print-command"]) == 0
    assert reverse_api_discover.main([
        "microcenter", "--tool", "definitely-not-installed-xyz",
    ]) == 2
