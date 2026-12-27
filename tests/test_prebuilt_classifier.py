import pytest

import scrapers.prebuilt as prebuilt
from scrapers.prebuilt import _is_component, _is_prebuilt


def test_sama_aio_is_not_a_prebuilt():
    titles = [
        "360mm SAMA SM360 AIO Liquid CPU Cooler w/ LCD Display (Black) $49.99 + Free Shipping",
        "SAMA L40 240mm AIO Liquid CPU Cooler w/ ARGB PWM Fans (White) $29.99 + Free Shipping",
    ]
    for title in titles:
        assert _is_component(title), title
        assert not _is_prebuilt(title), title


def test_gaming_case_is_not_a_prebuilt():
    title = (
        "GAMDIAS E-ATX Mid-Tower Gaming PC Case with 3X 120mm ARGB Fans, "
        "Tempered Glass Side Panel, Swing Door, PSU Shroud, ATX Support, "
        "Desktop Computer Case for RGB Builds TALOS P1A $50"
    )
    assert _is_component(title)
    assert not _is_prebuilt(title)


def test_genuine_prebuilts_with_aio_specs_still_pass():
    titles = [
        (
            "Skytech Gaming PC Desktop, Ryzen 7 9800X3D, RX 9070 XT, 32GB RAM, "
            "1TB SSD, Windows 11, 360 ARGB AIO"
        ),
        (
            "CyberPowerPC Gaming PC: Ryzen 7 9800X3D, RX 9070 XT 16GB, X870E, "
            "32GB DDR5-6000, 2TB SSD, 360mm LCD AIO - $2,283.80 + Free Shipping"
        ),
        "Periphio Reaper Gaming PC 1080p Gaming Bundle - $899.97 (10% Off)",
    ]
    for title in titles:
        assert not _is_component(title), title
        assert _is_prebuilt(title), title


def test_prebuilt_price_parser_uses_shared_sale_price_rules():
    assert prebuilt._parse_price(
        "HP Gaming Desktop original $999.99 now $799.99"
    ) == 799.99
    assert prebuilt._parse_price("Dell Gaming Desktop From $799.99") is None
    assert prebuilt._parse_price("Widget starting at $79.99") is None
    assert prebuilt._parse_price("Widget $49.99 - $79.99") is None
    assert prebuilt._parse_price("Save $200 on this $1,499 Gaming PC") == 1499


def test_prebuilt_slickdeals_rss_uses_defusedxml_and_skips_entities(
        monkeypatch):
    class Response:
        def __init__(self, content):
            self.content = content

        def raise_for_status(self):
            return None

    evil = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b"<rss><channel><item><title>&xxe;</title>"
        b"<link>https://slickdeals.net/f/evil</link></item></channel></rss>"
    )
    monkeypatch.setattr(
        prebuilt.requests, "get", lambda *a, **k: Response(evil)
    )
    with pytest.raises(RuntimeError):
        prebuilt.scrape_prebuilts()

    normal = (
        b"<rss><channel><item>"
        b"<title>HP Gaming Desktop original $999.99 now $799.99</title>"
        b"<link>https://slickdeals.net/f/123</link>"
        b"<description>Gaming desktop</description>"
        b"</item></channel></rss>"
    )
    monkeypatch.setattr(
        prebuilt.requests, "get", lambda *a, **k: Response(normal)
    )
    rows = prebuilt.scrape_prebuilts()
    assert len(rows) == 1
    assert rows[0]["price"] == 799.99
