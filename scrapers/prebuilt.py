import re
import requests

SYSTEM_WORDS = ["laptop", "notebook", "chromebook", "macbook", "tablet", "phone", "monitor", "keyboard", "mouse"]
BRANDS = ["hp", "dell", "lenovo", "acer", "asus", "msi", "alienware", "omen", "victus", "ideacentre", "inspiron", "optiplex", "vostro", "thinkcentre", "mac mini", "msi", "corsair", "ibuypower", "cyberpower", "skytech", "clx"]

# A cooler or case can mention "gaming PC" in its marketing copy without being
# a complete system. Match the component head, then require enough independent
# system-spec categories before treating the title as a prebuilt.
COMPONENT_HEAD_RE = re.compile(
    r"\b(?:"
    r"(?:aio|liquid|air|water)\b[^|,]{0,30}\bcooler\b|"
    r"\bcpu\s+(?:cooler|fan)\b|"
    r"(?:gaming|desktop|computer|pc)\s+case\b|"
    r"(?:mid|full|mini)[- ]tower\b|"
    r"\bchassis\b|"
    r"\b(?:atx|matx|m-atx|micro-atx|e-atx|itx)\s+case\b"
    r")",
    re.I,
)
SYSTEM_SPEC_RES = (
    re.compile(r"\b(?:ryzen|core\s*i[3579]|core\s*ultra|intel\s*ultra|ultra\s*[3579]|threadripper)\b", re.I),
    re.compile(r"\b(?:rtx|gtx|geforce|radeon|rx\s*\d{3,4})\b", re.I),
    re.compile(r"\b\d+\s*GB\b", re.I),
    re.compile(r"\b(?:ssd|nvme|hdd|hard\s+drive)\b", re.I),
    re.compile(r"\bwindows\s*1[01]\b", re.I),
    re.compile(r"\b(?:gaming\s+desktop|gaming\s+pc|desktop\s+pc|desktop\s+computer|pre-?built|tower\s+pc)\b", re.I),
)


def _system_spec_categories(title):
    return sum(1 for rx in SYSTEM_SPEC_RES if rx.search(title or ""))


def _is_component(title):
    """True for a standalone cooler/case even if it mentions a gaming PC."""
    if not COMPONENT_HEAD_RE.search(title or ""):
        return False
    return _system_spec_categories(title) < 3

def _parse_price(title):
    for match in re.finditer(r"\$\s*([\d,]+(?:\.\d{2})?)", title or ""):
        before = (title or "")[max(0, match.start() - 30):match.start()].lower()
        after = (title or "")[match.end():match.end() + 14].lower()
        if re.search(r"(?:save|saves|was|reg\.?|regular|list|msrp|compare)\s*$", before):
            continue
        if re.match(r"\s*(?:off|less|savings|gift\s*card|rebate|coupon)\b", after):
            continue
        if re.search(r"(?:gift\s*card|coupon|rebate)\s*$", before):
            continue
        if "gift card" in before or "coupon" in before or "rebate" in before:
            continue
        try:
            price = float(match.group(1).replace(",", ""))
        except ValueError:
            continue
        if price >= 100:
            return price
    return None

def _is_prebuilt(title):
    low = title.lower()
    if any(w in low for w in SYSTEM_WORDS):
        return False
    if _is_component(title):
        return False
    if "desktop" in low and any(b in low for b in BRANDS):
        return True
    if any(w in low for w in ["gaming desktop", "prebuilt", "desktop pc", "desktop computer", "gaming pc", "tower pc", "desktop tower"]):
        return True
    return False

def scrape_prebuilts():
    queries = ["gaming desktop", "prebuilt pc", "gaming pc"]
    seen = set()
    out = []
    for q in queries:
        url = "https://slickdeals.net/newsearch.php?src=SearchBarV2&q=" + q.replace(" ", "+") + "&searcharea=deals&searchin=first&rss=1"
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}, timeout=20)
            r.raise_for_status()
            import xml.etree.ElementTree as ET
            root = ET.fromstring(r.content)
        except Exception:
            continue
        for it in root.findall(".//item"):
            title = (it.findtext("title") or "").strip()
            link = (it.findtext("link") or "").strip()
            desc = (it.findtext("description") or "").strip()
            if not title or link in seen:
                continue
            if not link.startswith(("http://", "https://")):
                continue
            if not _is_prebuilt(title):
                continue
            seen.add(link)
            price = _parse_price(title)
            brand = title.split()[0] if title.split() else None
            out.append({
                "name": title,
                "brand": brand,
                "price": price,
                "value": (round(1.0 / price, 4) if price else None),
                "source": "Slickdeals",
                "source_url": link,
                "link": link,
                "prev_price": None,
                "price_change_pct": None,
            })
    return out[:60]