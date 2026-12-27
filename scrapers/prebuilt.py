import re
import requests
from defusedxml import ElementTree as ET

import http_limits
from deal_text import parse_price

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

_MERCHANT_RE = r"(?:best\s+buy|walmart|staples|micro\s+center|newegg|b&h|amazon|target|costco|adorama|bjs\s+wholesale\s+club)"
_PRICE_RE = r"\$\s*[\d,]+(?:\.\d{2})?"


def _system_spec_categories(title):
    return sum(1 for rx in SYSTEM_SPEC_RES if rx.search(title or ""))


def _is_component(title):
    """True for a standalone cooler/case even if it mentions a gaming PC."""
    if not COMPONENT_HEAD_RE.search(title or ""):
        return False
    return _system_spec_categories(title) < 3


def _parse_price(title):
    return parse_price(title)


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


def _normalize_name(title):
    """Strip price/merchant/shipping fluff so reposts keep one identity."""
    original = " ".join(str(title or "").split())
    name = original
    name = re.sub(
        r"^(?:" + _MERCHANT_RE + r"\s*:?\s*)?" + _PRICE_RE + r"\s*",
        "", name, flags=re.I,
    )
    name = re.sub(r"^" + _MERCHANT_RE + r"\s*:\s*", "", name, flags=re.I)
    name = re.sub(r"^" + _MERCHANT_RE + r"\s+", "", name, flags=re.I)
    for _ in range(4):
        updated = re.sub(
            r"\s*(?:[-\u2013\u2014|:]\s*)?" + _PRICE_RE + r"(?:\s*(?:\+\s*(?:free\s+(?:shipping|ship|s&h)|s&h)|at\s+.+?|\([^)]*\)))?\s*$",
            "", name, flags=re.I,
        )
        if updated == name:
            break
        name = updated
    name = re.sub(
        r"\s+at\s+" + _MERCHANT_RE + r"\s*$", "", name, flags=re.I
    )
    name = re.sub(
        r"\s*\((?:in[- ]store pickup only|[^)]*off)\)\s*$",
        "", name, flags=re.I,
    )
    name = name.strip(" -\u2013\u2014|:,")
    return name or original


def scrape_prebuilts():
    queries = ["gaming desktop", "prebuilt pc", "gaming pc"]
    seen = set()
    seen_names = set()
    failures = []
    out = []
    for q in queries:
        url = "https://slickdeals.net/newsearch.php?src=SearchBarV2&q=" + q.replace(" ", "+") + "&searcharea=deals&searchin=first&rss=1"
        response = None
        try:
            response = requests.get(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                timeout=20, stream=True,
            )
            response.raise_for_status()
            content = http_limits.read_bytes(response)
            root = ET.fromstring(content)
        except Exception as exc:
            failures.append(f"{q}: {exc}")
            continue
        finally:
            if response is not None:
                http_limits.close_response(response)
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
            name = _normalize_name(title)
            name_key = name.lower()
            if name_key in seen_names:
                continue
            seen.add(link)
            seen_names.add(name_key)
            price = _parse_price(title)
            brand = name.split()[0] if name.split() else None
            out.append({
                "name": name,
                "brand": brand,
                "price": price,
                "value": (round(1.0 / price, 4) if price else None),
                "source": "Slickdeals",
                "source_url": link,
                "link": link,
                "prev_price": None,
                "price_change_pct": None,
            })
    if failures:
        raise RuntimeError("prebuilt scrape incomplete: " + "; ".join(failures))
    return out[:60]
