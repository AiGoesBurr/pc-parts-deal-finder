import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import scripts.import_newegg as ne


def test_parse_cpu():
    r = ne.parse_cpu({
        "Name": "AMD Ryzen 7 9800X3D - Ryzen 7 9000 Series Zen 5 8-Core 5.2 GHz - Socket AM5 120W Desktop Processor",
        "Price": "439.99", "Link": "https://example.com/cpu",
    })
    assert r["category"] == "cpu"
    assert r["key"] == "ryzen79800x3d"
    assert r["socket"] == "AM5"
    assert r["cores"] == 8
    assert r["tdp"] == 120
    assert r["source"] == "Newegg"

    assert ne.parse_cpu({"Name": "Refurbished AMD Ryzen 7 9800X3D", "Price": "300"}) is None
    assert ne.parse_cpu({"Name": "AMD Ryzen 7 9800X3D OEM", "Price": "400"}) is None
    assert ne.parse_cpu({
        "Name": "Cooler Master Hyper 212 CPU Cooler for Intel Core i7-13700K",
        "Price": "39.99",
    }) is None
    assert ne._category_from_filename("newegg_cpu_cooler.csv") is None
    assert ne._category_from_filename("newegg_keyboard.csv") is None


def test_parse_gpu():
    r = ne.parse_gpu({
        "Name": "ASUS PRIME GeForce RTX 5070 Ti 16GB GDDR7 PCI Express 5.0 Graphics Card",
        "Price": "1399.99", "Link": "https://example.com/gpu",
    })
    assert r["category"] == "gpu"
    assert r["key"] == "rtx5070ti"
    assert r["brand"] == "NVIDIA"
    assert r["vram_gb"] == 16
    assert r["source"] == "Newegg"

    assert ne.parse_gpu({"Name": "Refurbished RTX 5070 Ti", "Price": "900"}) is None
    assert ne.parse_gpu({"Name": "RTX 5070 Ti water block", "Price": "100"}) is None
    assert ne.parse_gpu({
        "Name": "GPU Support Bracket for NVIDIA GeForce RTX 4090",
        "Price": "59.99",
    }) is None


def test_num_handles_commas_and_currency():
    assert ne._num("$1,299.99") == 1299.99
    assert ne._num("1,000 W") == 1000


def test_parse_memory():
    r = ne.parse_memory({
        "Name": "CORSAIR Vengeance 32GB (2 x 16GB) DDR5 6000 (PC5 48000) CL36 288-Pin PC RAM Desktop Memory",
        "Price": "199.99", "Link": "https://example.com/ram",
    })
    assert r["category"] == "memory"
    assert r["module_type"] == "DDR5"
    assert r["capacity_gb"] == 32
    assert r["modules"] == 2
    assert r["module_size_gb"] == 16
    assert r["speed_ghz"] == 6.0
    assert r["cas_timing"] == 36
    assert r["price_per_gb"] == round(199.99 / 32, 4)

    assert ne.parse_memory({"Name": "32GB ECC Registered DDR5 4800", "Price": "199"}) is None
    assert ne.parse_memory({"Name": "Refurbished 32GB DDR5 6000", "Price": "199"}) is None


def test_parse_motherboard():
    r = ne.parse_motherboard({
        "Name": "GIGABYTE X870E AORUS ELITE WIFI7 AM5 LGA 1718, ATX Motherboard, DDR5",
        "Price": "329.99", "Link": "https://example.com/mb",
    })
    assert r["category"] == "motherboard"
    assert r["socket"] == "AM5"
    assert r["form_factor"] == "ATX"

    r2 = ne.parse_motherboard({
        "Name": "GIGABYTE B550M GAMING X WIFI6 AM4 AMD B550 DDR4 Micro ATX Motherboard",
        "Price": "129.99",
    })
    assert r2["socket"] == "AM4"
    assert r2["form_factor"] == "Micro ATX"


def test_parse_case():
    r = ne.parse_case({
        "Name": "Lian Li V100 ATX Mid-Tower PC Case, Black, Tempered Glass",
        "Price": "99.99", "Link": "https://example.com/case",
    })
    assert r["category"] == "case"
    assert r["form_factor"] == "ATX Mid Tower"
    assert r["color"] == "Black"
    assert r["side_panel"] == "Tempered Glass"
    assert r["value"] == round(1.0 / 99.99, 4)


def test_parse_psu():
    r = ne.parse_psu({
        "Name": "CORSAIR RMe Series RM850e 850 W ATX 3.1 Compatible Cybenetics Gold Full Modular Power Supply",
        "Price": "119.99", "Link": "https://example.com/psu",
    })
    assert r["category"] == "psu"
    assert r["wattage"] == 850
    assert r["efficiency"] == "80+ Gold"
    assert r["modular"] == "Full"
    assert r["atx_version"] == "3.1"
    assert r["value"] == round(850 / 119.99, 4)

    assert ne.parse_psu({"Name": "Phanteks Revolt 1000W Cable-less PSU Only", "Price": "49.99"}) is None
    assert ne.parse_psu({"Name": "Refurbished MSI 850W Gold PSU", "Price": "50"}) is None


def test_parse_external():
    r = ne.parse_external({
        "Name": "WD Elements 20TB USB 3.0 Desktop External Hard Drive WDBWLG0200HBK-NESN Black",
        "Price": "299.99", "Link": "https://example.com/ext",
    })
    assert r["category"] == "external_storage"
    assert r["capacity_gb"] == 20000
    assert r["type"] == "External HDD"
    assert r["interface"] == "USB 3.0"
    assert r["color"] == "Black"
    assert r["price_per_gb"] == round(299.99 / 20000, 4)
