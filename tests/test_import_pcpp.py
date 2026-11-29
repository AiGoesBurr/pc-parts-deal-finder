import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from scripts.import_pcpp import extract_cpu_offers, extract_gpu_offers


def test_extract_cpu_offers():
    rows = [
        ["Name", "Core Count", "TDP", "Rating", "Price"],
        ["AMD Ryzen 7 9800X3D", "8", "120 W", "475", "$369.99"],
        ["AMD Ryzen 7 9800X3D", "8", "120 W", "475", "$399.99"],
        ["AMD Ryzen 5 9600X", "6", "65 W", "154", "$169.00"],
        ["AMD Athlon II X3 415e", "3", "45 W", "0", ""],
        ["AMD FX-8150", "8", "125 W", "16", "$88.02"],
    ]
    offers = extract_cpu_offers(rows, "2026-11-28T00:00:00+00:00")
    assert set(offers) == {"ryzen79800x3d", "ryzen59600x"}
    assert offers["ryzen79800x3d"]["price"] == 369.99
    assert offers["ryzen79800x3d"]["cores"] == 8
    assert offers["ryzen79800x3d"]["tdp"] == 120
    assert offers["ryzen79800x3d"]["source"] == "PCPartPicker"


def test_extract_gpu_offers():
    rows = [
        ["Name", "Chipset", "Memory", "Price"],
        ["Gigabyte GAMING OC", "Radeon RX 9070 XT", "16 GB", "$1034.99"],
        ["Asus PRIME OC", "Radeon RX 9070 XT", "16 GB", "$1079.99"],
        ["Sapphire PULSE", "Radeon RX 9060 XT", "16 GB", "$749.99"],
        ["No price", "GeForce RTX 5090", "32 GB", ""],
    ]
    offers = extract_gpu_offers(rows, "2026-11-28T00:00:00+00:00")
    assert set(offers) == {("rx9070xt", 16), ("rx9060xt", 16)}
    assert offers[("rx9070xt", 16)]["price"] == 1034.99
    assert offers[("rx9070xt", 16)]["name"] == "Radeon RX 9070 XT"
    assert offers[("rx9070xt", 16)]["source"] == "PCPartPicker"


def test_extract_cpu_offers_rejects_other_tables():
    rows = [["Name", "Price"], ["Some SSD", "$99.99"]]
    assert extract_cpu_offers(rows, "2026-11-28T00:00:00+00:00") is None
