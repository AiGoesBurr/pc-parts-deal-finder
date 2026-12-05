import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import newegg_quote


def _product(item, description, price, **extra):
    row = {
        "ItemNumber": item,
        "WebDescription": description,
        "Price": {"FinalPrice": price},
    }
    row.update(extra)
    return row


def setup_function():
    newegg_quote._CACHE.clear()


def test_live_quote_is_opt_in(monkeypatch):
    monkeypatch.delenv("NEWEGG_LIVE_QUOTE", raising=False)
    assert newegg_quote.enabled() is False
    assert newegg_quote.quote({"cpu": {"name": "Test CPU", "catalog_price": 100}}) is None


def test_pick_product_chooses_cheapest_exact_model():
    products = [
        _product("1", "GIGABYTE Radeon RX 9070 XT 16GB Graphics Card", 700),
        _product("2", "Sapphire Radeon RX 9070 16GB Graphics Card", 650),
        _product("3", "ASUS Radeon RX 9070 16GB Graphics Card", 670),
    ]
    chosen = newegg_quote._pick_product("gpu", "Radeon RX 9070", products)
    assert chosen["ItemNumber"] == "2"


def test_pick_product_rejects_a_different_model_suffix():
    products = [
        _product("1", "ASRock H810M-X LGA 1851 Intel H810 DDR5 Motherboard", 100),
        _product("2", "GIGABYTE H810M S2H GEN5 LGA 1851 Motherboard", 110),
    ]
    assert newegg_quote._pick_product(
        "motherboard", "ASRock H810M-P Gen5", products
    ) is None


def test_pick_product_rejects_a_prebuilt_pc():
    products = [
        _product(
            "1",
            "CLX SET Gaming Desktop - Ryzen 7 9700X, GeForce RTX 4070 SUPER 12GB",
            2700,
        )
    ]
    assert newegg_quote._pick_product(
        "gpu", "GeForce RTX 4070 SUPER", products
    ) is None


def test_pick_product_rejects_ti_variant_when_super_was_requested():
    products = [
        _product("1", "MSI GeForce RTX 4070 Ti SUPER 16GB Graphics Card", 800),
        _product("2", "ASUS GeForce RTX 4070 SUPER 12GB Graphics Card", 600),
    ]
    chosen = newegg_quote._pick_product("gpu", "GeForce RTX 4070 SUPER", products)
    assert chosen["ItemNumber"] == "2"


def test_query_for_memory_adds_type_and_capacity():
    query = newegg_quote.query_for_part(
        "memory",
        {"name": "PNY Performance 16 GB", "module_type": "DDR5", "capacity_gb": 16},
    )
    assert query == "PNY Performance 16 GB DDR5 16GB"


def test_stock_lookup_requires_an_exact_item_number(monkeypatch):
    calls = []

    def fake_rpc(url, tool_name, arguments, headers):
        calls.append(arguments["innerKeyword"])
        return {
            "adaptationItems": {
                "items": [
                    {"itemNumber": "wrong-item", "diyStock": True},
                    {"itemNumber": "19-118-628", "diyStock": False},
                ]
            }
        }

    monkeypatch.setattr(newegg_quote, "_rpc", fake_rpc)
    assert newegg_quote._stock_for_item("19-118-628", "cpu") == "out_of_stock"
    assert calls == ["19-118-628"]


def test_quote_combines_live_and_catalog_prices(monkeypatch):
    monkeypatch.setenv("NEWEGG_LIVE_QUOTE", "1")

    def fake_quote_part(category, part):
        if category == "cpu":
            return {
                "category": "cpu",
                "label": "CPU",
                "name": part["name"],
                "catalog_price": 200,
                "matched": True,
                "price": 250,
                "difference": 50,
                "stock": "in_stock",
                "stock_label": "In stock",
                "item_number": "19-118-628",
                "url": "https://www.newegg.com/p/19-118-628",
                "description": "Test CPU",
            }
        return {
            "category": category,
            "label": "GPU",
            "name": part["name"],
            "catalog_price": 300,
            "matched": False,
            "price": None,
            "difference": None,
            "stock": "unknown",
            "stock_label": "Stock not confirmed",
            "item_number": None,
            "url": None,
            "description": None,
        }

    monkeypatch.setattr(newegg_quote, "_quote_part", fake_quote_part)
    parts = {
        "cpu": {"name": "Test CPU", "catalog_price": 200},
        "gpu": {"name": "Test GPU", "catalog_price": 300},
    }
    result = newegg_quote.quote(parts, 1000, "gaming")
    assert result["matched_count"] == 1
    assert result["parts_count"] == 2
    assert result["all_matched"] is False
    assert result["live_subtotal"] == 250
    assert result["estimated_total"] == 550
    assert result["catalog_total"] == 500
    assert result["difference"] == 50
    assert result["budget"] == 1000
    assert result["budget_difference"] == 450

    # The second call must come from the server-side cache.
    monkeypatch.setattr(
        newegg_quote,
        "_quote_part",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("network")),
    )
    cached = newegg_quote.quote(parts, 900, "gaming")
    assert cached["budget"] == 900
    assert cached["budget_difference"] == 350


def test_quote_hides_when_no_part_matches(monkeypatch):
    monkeypatch.setenv("NEWEGG_LIVE_QUOTE", "1")
    monkeypatch.setattr(
        newegg_quote,
        "_quote_part",
        lambda category, part: {
            "category": category,
            "label": category,
            "name": part["name"],
            "catalog_price": 100,
            "matched": False,
            "price": None,
            "difference": None,
            "stock": "unknown",
            "stock_label": "Stock not confirmed",
            "item_number": None,
            "url": None,
            "description": None,
        },
    )
    assert newegg_quote.quote({"cpu": {"name": "Test CPU", "catalog_price": 100}}) is None
