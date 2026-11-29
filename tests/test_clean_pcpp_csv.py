import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from scripts.clean_pcpp_csv import clean_rows


def test_clean_rows():
    rows = [
        ["", "Name", "Core Count", "Performance Core Clock", "Microarchitecture", "Rating", "Price"],
        ["", "AMD Ryzen 7 9800X3D (475)", "Core Count8", "Performance Core Clock4.7 GHz",
         "MicroarchitectureZen 5", "(475)", "$369.99Add"],
        ["", "AMD Ryzen 7 9800X3D (475)", "Core Count8", "Performance Core Clock4.7 GHz",
         "MicroarchitectureZen 5", "(475)", "$369.99Add"],
        ["", "Intel Core i5-6600 (52)", "Core Count4", "Performance Core Clock3.3 GHz",
         "MicroarchitectureSkylake", "(52)", "Add"],
    ]
    cleaned = clean_rows(rows)
    assert cleaned[0] == ["Name", "Core Count", "Performance Core Clock",
                          "Microarchitecture", "Rating", "Price"]
    assert cleaned[1] == ["AMD Ryzen 7 9800X3D", "8", "4.7 GHz", "Zen 5", "475", "$369.99"]
    assert cleaned[2][0] == "Intel Core i5-6600"
    assert cleaned[2][-1] == ""
    assert len(cleaned) == 3
