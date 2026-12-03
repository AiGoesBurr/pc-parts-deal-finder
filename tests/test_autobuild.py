import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import autobuild


def _row(name, price, **extra):
    row = {"name": name, "price": price}
    row.update(extra)
    return row


def test_attempt_picks_a_cheaper_gpu_that_fits_the_total_budget():
    cpu = _row("AMD Ryzen 5 7600", 290, mark=20000, tdp=65, socket="AM5")
    board = _row("Test B650", 120, socket="AM5", form_factor="ATX", max_ram_gb=128)
    ram = _row("Corsair 32 GB DDR5", 80, module_type="DDR5", capacity_gb=32,
               price_per_gb=2.5)
    case = _row("Test ATX Case", 80, form_factor="ATX Mid Tower")
    storage = _row("Test NVMe 1 TB", 80, price_per_gb=0.08, capacity_gb=1000)
    cooler = _row("Test Cooler", 50)
    expensive_gpu = _row("RTX 4070", 400, score=20000, vram_gb=12)
    cheaper_gpu = _row("RTX 4060", 200, score=15000, vram_gb=8)
    psu = _row("Test 850 W", 100, wattage=850, efficiency="80+ Gold")
    ctx = {
        "boards": {"AM5": [board]},
        "rams": {"DDR5": [ram]},
        "gpus": [expensive_gpu, cheaper_gpu],
        "storages": [storage],
        "psus": [psu],
        "cases": [case],
        "coolers": [cooler],
    }
    picks = autobuild._attempt(cpu, "AM5", 1000, 1.25, ctx)
    assert picks is not None
    assert picks["gpu"]["name"] == "RTX 4060"
    assert sum(row["price"] for row in picks.values()) <= 1000
