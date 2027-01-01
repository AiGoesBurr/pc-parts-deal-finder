import math
import re

BRONZE_PLUS = {"80+ Bronze", "80+ Silver", "80+ Gold", "80+ Platinum", "80+ Titanium"}
SUPPORTED_PLATFORMS = {"AM4", "AM5", "LGA1200", "LGA1700", "LGA1851"}
PLATFORM_RAM = {"AM4": "DDR4", "LGA1200": "DDR4", "AM5": "DDR5", "LGA1851": "DDR5"}

RYZEN_RE = re.compile(r"Ryzen (?:AI )?(?:\d )?(?:PRO )?(\d)(\d{3})")
INTEL_RE = re.compile(r"Core i([3579])-(\d{4,5})")
ULTRA_RE = re.compile(r"Core Ultra [579] (\d{3})")
MOBILE_RE = re.compile(
    r"\d{3,5}(?:HRE|HX3D|HX|HL|HE|HK|HS|H|U|Y|P|V|G\d)(?![A-Za-z0-9])"
)
# Server and workstation parts are not useful "best value" picks for a desktop
# builder, even when they happen to have a price.
SERVER_RE = re.compile(
    r"EPYC|Threadripper|Xeon|Opteron|Atom|Celeron|Pentium|Athlon|"
    r"Embedded|Workstation|Server",
    re.I,
)
# Only current retail generations are ranked. Older cards are still visible in
# the full table, but they no longer win the "best value" lists.
GPU_RE = re.compile(
    r"GeForce RTX (?:40|50)\d{2}|Radeon RX (?:7|9)\d{3}|Arc [AB]\d{3}",
    re.I,
)
GPU_EXCLUDE_RE = re.compile(
    r"Laptop|Mobile|Max-Q|Notebook|Mobility|Quadro|FirePro|FireGL|Radeon Pro|RTX PRO|Tesla|GRID|Embedded|Vega|Iris|UHD|"
    r"\b\d{4}[MS]\b",
    re.I,
)
PSU_GOOD_RE = re.compile(
    r"SeaSonic|Seasonic|Super Flower|Corsair (?:RM|SF|HX|AX|TX)\d|"
    r"EVGA SuperNOVA|be quiet|MSI MPG|MSI MAG|NZXT C\d|Toughpower GF|"
    r"MWE Gold|Gigabyte UD|AORUS|ROG |TUF |Lian Li|Montech Titan|XPG Core|"
    r"Deepcool P[XM]|Phanteks AMP|SilverStone|Revolution|Hydro G|Focus|"
    r"PRIME|Vertex|Dark Power|Straight Power|Pure Power",
    re.I,
)
PSU_BAD_RE = re.compile(
    r"Apevia|Raidmax|GAMDIAS|Rosewill ARC|Cougar VTE|Gigabyte P-B|EVGA B[AR]\b|"
    r"Great Wall|Huntkey|Segotep|KOLINK|Mars Gaming|Tacens|TooQ|Sharkoon|"
    r"LC-Power|Inter-Tech|Chieftec|Aerocool|Xigmatek|Zalman|Raptor|"
    r"Combat|PowerMan",
    re.I,
)
# Front-page storage and PSU picks are limited to families that are still
# relevant. Storage and PSU rows come from a December 2020 mirror snapshot, so
# this is a conservative floor, not a complete current catalogue. The full
# tables still show every part.
CURRENT_NVME_RE = re.compile(
    r"Samsung.*\b990(?: Pro)?\b|Samsung.*9100 Pro|"
    r"(?:WD_BLACK|WD Blue|WD Black|Western Digital).*SN(?:850X|770|7100|580|5000|5100)|"
    r"Crucial (?:P3(?: Plus)?|T500|T700|T705|P310|E100)|"
    r"Seagate FireCuda (?:530|540)|"
    r"Sabrent Rocket (?:4 Plus|5)|"
    r"Corsair (?:MP600 (?:Pro|XT)|MP700)|"
    r"Kingston (?:KC3000|Fury Renegade|NV[23])|"
    r"(?:SK hynix )?Platinum P41|Solidigm P44 Pro|P41 Plus|"
    r"ADATA (?:Legend (?:800|900|960)|XPG Gammix S70)|"
    r"Team(?: Group)? (?:T-Force |T-FORCE )?(?:G50|NV5000|MP44)|"
    r"Silicon Power (?:UD90|US75|XS70)|"
    r"Lexar (?:NM790|NM620|NQ790)|"
    r"MSI Spatium M(?:480|470|450)|"
    r"Gigabyte Aorus Gen[45]|"
    r"SanDisk Extreme|"
    r"Mushkin (?:Vortex|Delta)|HP FX900 Pro",
    re.I,
)
CURRENT_PSU_RE = re.compile(
    r"Corsair (?:RMx \(202[4-9]\)|RM\d{3}x|RMx Shift|RMe|RM\d{3}e|HX\d|AX\d|SF\d)|"
    r"SeaSonic (?:Focus (?:GX|PX)|Vertex|PRIME (?:GX|PX|TX))|"
    r"be quiet! (?:Pure Power 1[23]|Straight Power 12|Dark Power 1[34])|"
    r"MSI (?:MAG|MPG) A\d{3}(?:GL|BN|GF|G)|"
    r"NZXT C\b|"
    r"Thermaltake Toughpower (?:GF3|GF A3)|"
    r"Super Flower Leadex (?:V|VI|VII)|"
    r"FSP(?: Group)? (?:Hydro G Pro|Hydro GE|Hydro GT Pro)|"
    r"ADATA XPG (?:Core Reactor II|Cybercore)|"
    r"Lian Li Edge|Montech (?:Titan|Century)|"
    r"Deepcool (?:PX-G|PQ-M|PN-M)|Phanteks AMP GH|"
    r"Asus ROG (?:Strix|Thor)|"
    r"Gigabyte (?:UD-GM|Aorus Elite)|"
    r"Cooler Master MWE Gold V2|"
    r"SilverStone (?:DA-G|HELA)|"
    r"Antec NE\d+G M|"
    r"EVGA SuperNOVA (?:G6|GT|P6|T2)",
    re.I,
)
MEMORY_GOOD_RE = re.compile(
    r"Corsair|G\.?\s*Skill|Kingston|Crucial|Team\s*Group|Teamgroup|\bTeam\b|"
    r"Patriot|Silicon Power|PNY|ADATA|Lexar|Samsung|SK hynix|Klevv|V-?Color|"
    r"GeIL|Mushkin|XPG|OLOy|Biwin|Predator|FURY|Vengeance|Ripjaws|Trident|"
    r"Flare|Ballistix|Dominator",
    re.I,
)
SODIMM_RE = re.compile(
    r"SO-?DIMM|SODIMM|Notebook|Laptop|"
    r"FURY Impact|Vengeance SODIMM|Ripjaws SO-DIMM|"
    r"\bSP\d+GBSVU|"
    r"\bAD5S\d|"
    r"\b(?:M425R|M471A)",
    re.I,
)
# Crucial DDR5 SO-DIMM part numbers end in S5 (CT32G48C40S5); desktop UDIMMs
# use U5. The mirror does not store a DIMM form factor, so match the SKU.
CRUCIAL_SODIMM_RE = re.compile(r"\bCT\d+K?\d+G\d+C\d+S\d\b", re.I)
DESKTOP_MEMORY_BAD_RE = re.compile(
    r"(?<!non-)(?<!non )\bECC\b|\bRegistered\b|\bBuffered\b|\bRDIMM\b|"
    r"\bLRDIMM\b|\bServer\b|\bWorkstation\b",
    re.I,
)


def _finite_num(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _intel_gen(digits):
    return int(digits[:2]) if len(digits) == 5 else int(digits[0])


def _normalize_cpu_name(name):
    n = (name or "").lower()
    # Marketplace titles sometimes insert the series number before the model:
    # "Ryzen 5 9000 9600" / "Ryzen 7 9000 Series 9800X3D". Drop that redundant
    # series token so every importer derives the same model key.
    return re.sub(
        r"\b(ryzen\s+(?:ai\s+)?(?:pro\s+)?[3579])\s+(?:5000|7000|8000|9000)(?:\s+series)?\s+(?=\d{4}[a-z0-9]*)",
        r"\1 ",
        n,
        flags=re.I,
    )


def cpu_model_key(name):
    """Normalize a CPU name to a key shared by PassMark and Newegg listings."""
    n = _normalize_cpu_name(name)
    m = re.search(r"ryzen\s+(?:ai\s+)?(?:pro\s+)?(\d)\s+(\d{4}[a-z0-9]*)", n)
    if m:
        return f"ryzen{m.group(1)}{m.group(2)}"
    m = re.search(r"core\s+ultra\s+([579])\s+(\d{3}[a-z]*)", n)
    if m:
        return f"ultra{m.group(1)}{m.group(2)}"
    m = re.search(r"core\s+i([3579])-(\d{4,5}[a-z0-9]*)", n)
    if m:
        return f"i{m.group(1)}-{m.group(2)}"
    m = re.search(r"threadripper\s+(?:pro\s+)?(\d{4}[a-z]*)", n)
    if m:
        return f"threadripper{m.group(1)}"
    m = re.search(r"epyc\s+(\d{4}[a-z]*)", n)
    if m:
        return f"epyc{m.group(1)}"
    return None


def gpu_model_key(name):
    """Normalize a GPU name to a chipset key shared by benchmark and retail rows."""
    n = (name or "").lower()
    if re.search(r"laptop|notebook|mobile|max-q|water block|backplate|adapter|cable", n):
        return None
    if re.search(r"\b(?:rx|rtx)\s*\d{4}\s*[sm]\b", n):
        return None
    m = re.search(r"\b(rtx|gtx)\s*(\d{4})\s*(ti\s*super|ti|super|d)?\b", n)
    if m:
        suffix = re.sub(r"\s+", "", m.group(3) or "")
        return f"{m.group(1)}{m.group(2)}{suffix}"
    m = re.search(r"\brx\s*(\d{4})\s*(xtx|xt|gre)?", n)
    if m:
        return f"rx{m.group(1)}{m.group(2) or ''}"
    m = re.search(r"\barc\s*([ab]\d{3})\b", n)
    if m:
        return f"arc{m.group(1)}"
    return None


def cpu_socket(name):
    name = name or ""
    if MOBILE_RE.search(name):
        return None
    m = RYZEN_RE.search(name)
    if m:
        gen = m.group(1)
        if gen in "2345":
            return "AM4"
        if gen in "789":
            return "AM5"
        return None
    m = INTEL_RE.search(name)
    if m:
        gen = _intel_gen(m.group(2))
        if gen in (10, 11):
            return "LGA1200"
        if gen in (12, 13, 14):
            return "LGA1700"
        return None
    m = ULTRA_RE.search(name)
    if m and m.group(1).startswith("2"):
        return "LGA1851"
    return None


def is_current_cpu(name):
    name = name or ""
    if MOBILE_RE.search(name) or SERVER_RE.search(name):
        return False
    m = RYZEN_RE.search(name)
    if m:
        # Ryzen 5000/7000/8000/9000 are the current consumer generations.
        return m.group(1) in "5789"
    m = INTEL_RE.search(name)
    if m:
        return _intel_gen(m.group(2)) >= 12
    return bool(ULTRA_RE.search(name))


def is_current_gpu(name):
    name = name or ""
    if GPU_EXCLUDE_RE.search(name):
        return False
    return bool(GPU_RE.search(name))


def is_quality_psu(r):
    """A conservative shortlist for the front-page value picks.

    The full table still shows every 80+ unit, but the front page should not
    recommend known low-end lines just because they are cheap per watt.
    """
    name = r.get("name") or ""
    if PSU_BAD_RE.search(name):
        return False
    if PSU_GOOD_RE.search(name):
        return True
    return r.get("efficiency") in ("80+ Gold", "80+ Platinum", "80+ Titanium")


def is_nvme_storage(r):
    interface = (r.get("interface") or "").lower()
    if "sata" in interface or "b+m" in interface:
        return False
    return interface == "m.2 (m)" or "pcie" in interface


STORAGE_HDD_NAME_RE = re.compile(
    r"\bhdd\b|hard\s*(?:disk\s*)?drive|\bhard\s+disk\b|"
    r"\b(?:5400|5900|7200|10000|15000)\s*rpm\b|\b7\.2k\s*rpm\b|\bsas\b",
    re.I,
)
STORAGE_SSD_NAME_RE = re.compile(r"\bssd\b|solid\s*state", re.I)


def looks_like_hdd_name(name):
    """True for HDD/SAS names not explicitly marked as a solid-state drive."""
    text = str(name or "")
    return bool(STORAGE_HDD_NAME_RE.search(text)) and not bool(
        STORAGE_SSD_NAME_RE.search(text)
    )


def is_current_storage(r):
    """A current/reputable NVMe family, not a discontinued QLC or budget drive."""
    if r.get("storage_type") not in (None, "SSD"):
        return False
    if looks_like_hdd_name(r.get("name")):
        return False
    if not is_nvme_storage(r):
        return False
    name = r.get("name") or ""
    if re.search(r"\brefurbished\b|\brenewed\b|\bused\b", name, re.I):
        return False
    return bool(CURRENT_NVME_RE.search(name))


def is_current_psu(r):
    """A Gold-or-better ATX 3.x unit from a current line."""
    if not is_quality_psu(r):
        return False
    if r.get("efficiency") not in ("80+ Gold", "80+ Platinum", "80+ Titanium"):
        return False
    atx = r.get("atx_version")
    if atx is not None:
        try:
            return float(atx) >= 3.0
        except (TypeError, ValueError):
            pass
    return bool(CURRENT_PSU_RE.search(r.get("name") or ""))


def is_desktop_memory(r):
    """Reject ECC/registered and SO-DIMM memory for desktop builds."""
    if r.get("module_type") not in ("DDR4", "DDR5"):
        return False
    if r.get("error_correction") not in (None, "Non-ECC / Unbuffered"):
        return False
    name = r.get("name") or ""
    if (DESKTOP_MEMORY_BAD_RE.search(name) or SODIMM_RE.search(name)
            or CRUCIAL_SODIMM_RE.search(name)):
        return False
    return (_finite_num(r.get("capacity_gb")) or 0) >= 16


def is_consumer_memory(r):
    """Desktop DDR5 only for the front-page RAM picks.

    DDR5 rows from the mirror have no ECC field, so a missing value is treated
    as consumer memory; known ECC/registered and SO-DIMM part numbers are
    rejected by name.
    """
    if r.get("module_type") != "DDR5" or not is_desktop_memory(r):
        return False
    if not MEMORY_GOOD_RE.search(r.get("name") or ""):
        return False
    return True


def gpu_price_floor(score):
    s = score or 0
    if s < 6000:
        return 50
    if s < 12000:
        return 120
    if s < 18000:
        return 200
    if s < 25000:
        return 350
    return 550


def gpu_power_estimate(score):
    s = score or 0
    if s <= 0:
        return 250
    for limit, watts in (
        (6000, 120), (12000, 180), (18000, 230), (25000, 290),
        (30000, 340), (35000, 450), (40000, 575), (50000, 650),
    ):
        if s < limit:
            return watts
    return 650


def psu_required_watts(cpu, gpu):
    return (cpu.get("tdp") or 105) + gpu_power_estimate(gpu.get("score")) + 150


def board_ram_type(board):
    socket = board.get("socket")
    if socket in PLATFORM_RAM:
        return PLATFORM_RAM[socket]
    if socket == "LGA1700":
        name = (board.get("name") or "").upper()
        if re.search(r"DDR\s*4|(?<![A-Z0-9])D4(?![A-Z0-9])", name):
            return "DDR4"
        if re.search(r"DDR\s*5|(?<![A-Z0-9])D5(?![A-Z0-9])", name):
            return "DDR5"
        # Almost all LGA1700 boards without an explicit DDR4/D4 marker are
        # DDR5; leaving this unknown prevents autobuild from ever selecting a
        # DDR5 platform.
        return "DDR5"
    return None


def board_form_ok(board):
    return (board.get("form_factor") or "").lower() in ("atx", "micro atx", "mini itx")


def case_fits_board(board, case):
    ff = (board.get("form_factor") or "").lower()
    cf = (case.get("form_factor") or "").lower().replace(" ", "")
    if ff == "atx":
        return cf.startswith("atx") or ("atx" in cf and "micro" not in cf)
    if ff == "micro atx":
        return "atx" in cf
    if ff == "mini itx":
        return True
    return False


USED_RE = re.compile(
    r"\b(?:refurbished|used|renewed|open\s*box|pre-?owned|returned|2nd\s*hand|"
    r"scratched|scratch\s*(?:and|&)\s*dent)\b",
    re.I,
)


def is_eligible(cat, r):
    """Current, priced parts only. Used for dashboards, leaderboards and auto-build."""
    if not isinstance(r, dict):
        return False
    if USED_RE.search(str(r.get("name") or "")):
        return False
    price = _finite_num(r.get("price"))
    if price is None or price <= 0:
        return False
    name = str(r.get("name") or "")
    if cat == "cpu":
        return is_current_cpu(name) and price >= 40
    if cat == "gpu":
        score = _finite_num(r.get("score")) or 0
        return score > 0 and is_current_gpu(name) and price >= gpu_price_floor(score)
    if cat == "memory":
        return is_desktop_memory(r) and price >= 15
    if cat == "storage":
        return (
            r.get("storage_type") == "SSD"
            and not looks_like_hdd_name(name)
            and (_finite_num(r.get("capacity_gb")) or 0) >= 250
            and price >= 20
        )
    if cat == "psu":
        return (
            (_finite_num(r.get("wattage")) or 0) >= 450
            and r.get("efficiency") in BRONZE_PLUS
            and price >= 30
        )
    if cat == "motherboard":
        return r.get("socket") in SUPPORTED_PLATFORMS and price >= 60
    if cat == "case":
        return price >= 30 and "test bench" not in (r.get("form_factor") or "").lower()
    if cat == "cooler":
        return price >= 15
    if cat == "network":
        return price >= 10
    if cat == "ups":
        return price >= 30
    if cat == "sound":
        return price >= 10
    if cat == "webcam":
        return price >= 15
    if cat == "speakers":
        return price >= 10
    if cat == "external_storage":
        return price >= 10
    if cat == "router":
        return price >= 20
    if cat == "thermal_paste":
        return price >= 3
    if cat == "surge_protector":
        return price >= 5
    return True
