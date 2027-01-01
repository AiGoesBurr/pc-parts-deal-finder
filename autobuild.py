import hashlib
import threading

from ranking import (
    is_eligible, is_current_storage, is_current_psu, is_desktop_memory,
    cpu_socket, board_ram_type, board_form_ok, case_fits_board, psu_required_watts,
)

SHARES = {"gpu": 0.32, "cpu": 0.20, "motherboard": 0.11, "memory": 0.08,
          "storage": 0.08, "psu": 0.09, "case": 0.07, "cooler": 0.05}
MULTIPLIERS = (1.25, 1.6, 2.5)
DATA_NOTES = [
    "Cooler socket support isn't in our data. Check that the cooler fits your CPU before buying.",
    "Prices come from PassMark and PCPartPicker snapshots and may be out of date. Check the Buy links before you buy.",
]
_results = {}
_results_lock = threading.Lock()


def _context(cache, budget):
    boards = {}
    for b in cache.get("motherboard", []):
        if is_eligible("motherboard", b) and board_form_ok(b) and (b.get("max_ram_gb") or 16) >= 16:
            boards.setdefault(b.get("socket"), []).append(b)
    rams = {}
    for m in cache.get("memory", []):
        if (is_eligible("memory", m) and is_desktop_memory(m)
                and m.get("price_per_gb")):
            rams.setdefault(m.get("module_type"), []).append(m)
    cpus = []
    for c in cache.get("cpus", []):
        plat = cpu_socket(c.get("name"))
        if plat in boards and is_eligible("cpu", c) and c["price"] <= budget:
            cpus.append((c, plat))
    cpus.sort(key=lambda t: t[0].get("mark") or 0, reverse=True)
    # Keep the strongest options plus the cheapest ones. A tight budget often
    # needs a low-cost CPU that would otherwise be pushed out by the top-N
    # benchmark list.
    attempt = []
    seen = set()
    for item in cpus[:60] + sorted(cpus, key=lambda t: t[0].get("price") or 0)[:20]:
        key = id(item[0])
        if key in seen:
            continue
        seen.add(key)
        attempt.append(item)
    psus = [p for p in cache.get("psu", []) if is_eligible("psu", p) and is_current_psu(p)]
    return {
        "cpus": cpus,
        "attempt_cpus": attempt,
        "boards": boards,
        "rams": rams,
        "gpus": [g for g in cache.get("gpus", []) if is_eligible("gpu", g)],
        "storages": [s for s in cache.get("storage", [])
                     if is_eligible("storage", s) and is_current_storage(s)
                     and (s.get("capacity_gb") or 0) >= 500 and s.get("price_per_gb")],
        "psus": psus,
        "psus_sorted": sorted(psus, key=lambda p: p["price"]),
        "cases": [c for c in cache.get("case", []) if is_eligible("case", c)],
        "coolers": [c for c in cache.get("cooler", []) if is_eligible("cooler", c)],
    }


def _best(rows, cap, key, ok=None):
    best, best_key = None, None
    for r in rows:
        price = r.get("price")
        if price is None or price > cap:
            continue
        if ok is not None and not ok(r):
            continue
        k = key(r)
        if k is None:
            continue
        if best_key is None or k > best_key:
            best, best_key = r, k
    return best


def _cheapest(r):
    return -r["price"]


def _per_gb(r):
    return -r["price_per_gb"] if r.get("price_per_gb") else None


def _psu_for(ctx, needed):
    for p in ctx["psus_sorted"]:
        if p["wattage"] >= needed:
            return p
    return None


def _cheapest_psu(ctx, limit, needed):
    """Cheapest PSU under ``limit`` that covers the estimated load."""
    psus = ctx.get("psus_sorted") or sorted(
        ctx.get("psus", []), key=lambda p: p.get("price") or 1e9
    )
    for p in psus:
        if p["price"] > limit:
            return None
        if (p.get("wattage") or 0) >= needed:
            return p
    return None


def _attempt(cpu, plat, budget, mult, ctx):
    def cap(cat):
        return budget * SHARES[cat] * mult

    def floor_cap(rows, cap_value):
        """Do not exclude the cheapest compatible part just because the
        category's share is unrealistically low for a tight budget."""
        prices = [
            row["price"] for row in rows
            if isinstance(row.get("price"), (int, float)) and row["price"] > 0
        ]
        return max(cap_value, min(prices)) if prices else cap_value

    board_rows = ctx["boards"].get(plat, [])
    board = _best(board_rows, floor_cap(board_rows, cap("motherboard")), _cheapest)
    if board is None:
        return None
    ram_rows = ctx["rams"].get(board_ram_type(board), [])
    ram = _best(ram_rows, floor_cap(ram_rows, cap("memory")), _per_gb)
    case_rows = [r for r in ctx["cases"] if case_fits_board(board, r)]
    case = _best(case_rows, floor_cap(case_rows, cap("case")), _cheapest,
                 ok=lambda r: case_fits_board(board, r))
    storage = _best(ctx["storages"], floor_cap(ctx["storages"], cap("storage")), _per_gb)
    cooler = _best(ctx["coolers"], floor_cap(ctx["coolers"], cap("cooler")), _cheapest)
    if ram is None or case is None or storage is None or cooler is None:
        return None
    base_cost = sum(row["price"] for row in (cpu, board, ram, case, storage, cooler))
    # Try GPUs from strongest to weakest and keep the first one whose price plus
    # a matching PSU still fits the total budget. Picking the strongest GPU
    # under a category cap can otherwise return an over-budget build even when
    # a cheaper GPU would fit.
    gpus = sorted(
        ctx["gpus"],
        key=lambda row: row.get("score") or 0,
        reverse=True,
    )
    fallback = None
    fallback_total = None
    fallback_score = -1
    for gpu in gpus:
        if gpu["price"] > cap("gpu"):
            continue
        needed = psu_required_watts(cpu, gpu)
        fit_cap = budget - base_cost - gpu["price"]
        psu = None
        if fit_cap > 0:
            psu = _cheapest_psu(ctx, fit_cap, needed)
        if psu is not None:
            picks = {"cpu": cpu, "gpu": gpu, "motherboard": board, "memory": ram,
                     "psu": psu, "case": case, "storage": storage,
                     "cooler": cooler}
            if sum(row["price"] for row in picks.values()) <= budget:
                return picks
        # No fitting GPU/PSU combination under the budget: remember the
        # cheapest valid build so the UI can show how far over budget it is
        # instead of leaving the old selection and total on screen.
        psu = _cheapest_psu(ctx, cap("psu"), needed)
        if psu is None:
            continue
        picks = {"cpu": cpu, "gpu": gpu, "motherboard": board, "memory": ram,
                 "psu": psu, "case": case, "storage": storage, "cooler": cooler}
        total = sum(row["price"] for row in picks.values())
        score = (gpu.get("score") or 0) + (cpu.get("mark") or 0)
        if (fallback_total is None or total < fallback_total
                or (total == fallback_total and score > fallback_score)):
            fallback = picks
            fallback_total = total
            fallback_score = score
    return fallback


def _upgrade(picks, ctx, budget):
    """Swap in a stronger CPU and/or GPU (and a bigger PSU if needed) while staying in budget."""
    base_cpu, base_gpu, base_psu = picks["cpu"], picks["gpu"], picks["psu"]
    platform = cpu_socket(base_cpu.get("name"))
    others = sum(p["price"] for k, p in picks.items() if k not in ("cpu", "gpu", "psu"))
    best = None
    for cpu, plat in ctx["cpus"]:
        if plat != platform or (cpu.get("mark") or 0) < (base_cpu.get("mark") or 0):
            continue
        for gpu in ctx["gpus"]:
            if (gpu.get("score") or 0) < (base_gpu.get("score") or 0):
                continue
            needed = psu_required_watts(cpu, gpu)
            psu = base_psu if base_psu["wattage"] >= needed else _psu_for(ctx, needed)
            if psu is None:
                continue
            if others + cpu["price"] + gpu["price"] + psu["price"] > budget:
                continue
            score = (gpu.get("score") or 0) + (cpu.get("mark") or 0)
            if best is None or score > best[0]:
                best = (score, cpu, gpu, psu)
    if best is not None:
        _, picks["cpu"], picks["gpu"], picks["psu"] = best


def _score(picks):
    return (picks["gpu"].get("score") or 0) + (picks["cpu"].get("mark") or 0)


def _summary(row):
    return {"name": row.get("name"), "brand": row.get("brand"), "price": row.get("price")}


def _explanations(picks, needed_watts):
    cpu, gpu = picks["cpu"], picks["gpu"]
    board, ram = picks["motherboard"], picks["memory"]
    storage, psu = picks["storage"], picks["psu"]
    return {
        "cpu": f"Strong CPU Mark ({cpu.get('mark') or 'n/a'}) for this platform and budget.",
        "gpu": f"Highest GPU score that fits after the rest of the build (G3D {gpu.get('score') or 'n/a'}).",
        "motherboard": f"Lowest-priced board for the {board.get('socket') or 'CPU'} socket.",
        "memory": f"Best price per GB for {ram.get('module_type') or 'the board memory type'}.",
        "storage": f"Best price per GB with {storage.get('capacity_gb') or 'the available'} GB capacity.",
        "psu": f"Cheapest PSU covering the estimated {needed_watts} W load.",
        "case": "Lowest-priced case that fits the motherboard form factor.",
        "cooler": "Lowest-priced cooler in the current data; verify socket clearance.",
    }


def _build(cache, budget):
    if not cache or not cache.get("cpus"):
        return {"ok": False, "budget": budget, "warnings": DATA_NOTES,
                "message": "Parts data is still loading. Try again in a few minutes."}
    ctx = _context(cache, budget)
    candidates = []
    for mult in MULTIPLIERS:
        for cpu, plat in ctx["attempt_cpus"]:
            picks = _attempt(cpu, plat, budget, mult, ctx)
            if picks is not None:
                candidates.append(picks)
        if candidates:
            break
    candidates.sort(key=_score, reverse=True)
    under = None
    # First consider every valid build that fits. This catches cheap builds
    # that are not among the top few by score (for example a low-cost CPU with
    # a small GPU) instead of incorrectly reporting "over budget" for a build
    # whose total is already below the budget.
    for picks in candidates:
        total = sum(p["price"] for p in picks.values())
        if total > budget:
            continue
        if under is None or _score(picks) > _score(under[1]):
            under = (total, picks)
    # Then try upgrading the strongest candidates without going over.
    for picks in candidates[:3]:
        trial = dict(picks)
        _upgrade(trial, ctx, budget)
        total = sum(p["price"] for p in trial.values())
        if total > budget:
            continue
        if under is None or _score(trial) > _score(under[1]):
            under = (total, trial)
    if under is not None:
        total, picks = under
        over = False
    else:
        # Nothing fits under budget: return the valid build closest to the budget.
        if not candidates:
            return {"ok": False, "budget": budget, "warnings": DATA_NOTES,
                    "message": "No compatible build can be made with the current parts data. Try a higher budget."}
        best_over = min(candidates, key=lambda p: (sum(x["price"] for x in p.values()), -_score(p)))
        total = sum(p["price"] for p in best_over.values())
        picks = best_over
        over = True
    warnings = list(DATA_NOTES)
    if over:
        warnings = warnings + ["This is the closest build we could make; it is over your budget by "
                               + "{:.2f}".format(total - budget) + "."]
    needed_watts = psu_required_watts(picks["cpu"], picks["gpu"])
    gpu_score = picks["gpu"].get("score") or 0
    return {
        "ok": True,
        "budget": budget,
        "total": round(total, 2),
        "leftover": round(budget - total, 2),
        "over_budget": over,
        "platform": cpu_socket(picks["cpu"].get("name")),
        "picks": {cat: _summary(row) for cat, row in picks.items()},
        "explanations": _explanations(picks, needed_watts),
        "power_watts": needed_watts,
        "fps_1440p": max(15, min(240, round(gpu_score / 300))) if gpu_score else None,
        "warnings": warnings,
    }


def _cache_fingerprint(cache):
    """Hash the fields that can change a build result.

    Partial refreshes deliberately keep the previous ``_saved_at``, so the
    timestamp alone cannot safely key the result cache.
    """
    if not isinstance(cache, dict):
        return None
    fields = (
        "name", "price", "value", "mark", "score", "tdp", "socket",
        "module_type", "capacity_gb", "price_per_gb", "storage_type",
        "interface", "wattage", "price_per_watt", "efficiency", "form_factor",
        "atx_version", "error_correction", "radiator_size", "max_ram_gb",
        "color", "psu_wattage",
    )
    digest = hashlib.blake2b(digest_size=16)
    for name in ("cpus", "gpus", "motherboard", "memory", "storage",
                 "psu", "case", "cooler"):
        rows = cache.get(name) or []
        digest.update(name.encode("ascii"))
        digest.update(str(len(rows)).encode("ascii"))
        for row in rows:
            if not isinstance(row, dict):
                continue
            digest.update(repr(tuple(row.get(field) for field in fields)).encode("utf-8"))
    return digest.hexdigest()


def build_within_budget(cache, budget):
    key = (round(float(budget), 2), (cache or {}).get("_saved_at"),
           (cache or {}).get("_region"), _cache_fingerprint(cache))
    with _results_lock:
        cached = _results.get(key)
        if cached is not None:
            return cached
    result = _build(cache, budget)
    with _results_lock:
        _results.clear()
        _results[key] = result
    return result
