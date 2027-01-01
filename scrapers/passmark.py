import re
import time
from datetime import datetime, timezone
import requests
from bs4 import BeautifulSoup

import http_limits

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
FETCH_ATTEMPTS = 2
RETRY_DELAY_SECONDS = 2


def _clean_num(s):
    if s is None:
        return None
    s = s.strip().replace(",", "").replace("$", "").replace("*", "").strip()
    if s in ("", "NA", "N/A", "-"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _fetch_text(url):
    """Fetch a PassMark chart page with bounded reads and one transient retry."""
    last_error = None
    for attempt in range(FETCH_ATTEMPTS):
        r = None
        try:
            r = requests.get(url, headers=UA, timeout=90, stream=True)
            r.raise_for_status()
            return http_limits.read_text(r)
        except Exception as exc:
            last_error = exc
        finally:
            if r is not None:
                http_limits.close_response(r)
        if attempt + 1 < FETCH_ATTEMPTS:
            time.sleep(RETRY_DELAY_SECONDS)
    raise last_error or RuntimeError(f"failed to fetch {url}")


def _cpu_brand(name):
    low = name.lower()
    if "apple" in low:
        return "Apple"
    if "amd" in low:
        return "AMD"
    if "intel" in low:
        return "Intel"
    if "arm" in low:
        return "ARM"
    return name.split()[0]


def _gpu_brand(name):
    low = name.lower()
    if "geforce" in low or "rtx" in low or "gtx" in low or "quadro" in low or "tesla" in low or "nvidia" in low:
        return "NVIDIA"
    if "radeon" in low or "rx " in low or "rx-" in low or "amd" in low or "firegl" in low or "firepro" in low or "mobility" in low:
        return "AMD"
    if "arc" in low or "iris" in low or "uhd" in low or "intel" in low:
        return "Intel"
    return name.split()[0]


def _cpu_row(name, mark, rank, value, price, url):
    if value is None and mark is not None and price:
        value = round(mark / price, 2)
    return {
        "name": name,
        "brand": _cpu_brand(name),
        "cores": None,
        "threads": None,
        "socket": None,
        "tdp": None,
        "mark": mark,
        "rank": rank,
        "value": value,
        "price": price,
        "source": "PassMark CPU Benchmarks",
        "source_url": url,
    }


def _gpu_row(name, score, price, pct, url):
    return {
        "name": name,
        "brand": _gpu_brand(name),
        "vram_gb": None,
        "length": None,
        "score": score,
        "price": price,
        "percent": pct,
        "source": "PassMark Video Card Benchmarks",
        "source_url": url,
    }


def scrape_cpus():
    items = []
    seen = set()
    failures = []
    for url in ("https://cpubenchmark.net/cpu-list/intel", "https://cpubenchmark.net/cpu-list/amd", "https://cpubenchmark.net/cpu-list/other"):
        time.sleep(1)
        try:
            text = _fetch_text(url)
            soup = BeautifulSoup(text, "html.parser")
        except Exception as exc:
            failures.append(f"{url}: {exc}")
            continue
        tables = [t for t in soup.find_all("table") if "CPU Name" in t.get_text()]
        if not tables:
            failures.append(f"{url}: CPU table not found")
            continue
        table = tables[0]
        for tr in table.find_all("tr")[1:]:
            cells = [c.get_text(strip=True) for c in tr.find_all("td")]
            if len(cells) < 5:
                continue
            name = cells[0]
            mark = _clean_num(cells[1])
            rank = _clean_num(cells[2])
            value = _clean_num(cells[3])
            price = _clean_num(cells[4])
            if name in seen:
                continue
            seen.add(name)
            items.append(_cpu_row(name, mark, rank, value, price, url))
    if failures:
        raise RuntimeError("CPU scrape incomplete: " + "; ".join(failures))
    if not items:
        raise RuntimeError("CPU scrape returned no rows")
    stamp = datetime.now(timezone.utc).isoformat()
    for item in items:
        if item.get("price"):
            item["price_updated"] = stamp
    return items


GPU_TIER_URLS = [
    "https://videocardbenchmark.net/high_end_gpus.html",
    "https://videocardbenchmark.net/mid_range_gpus.html",
    "https://videocardbenchmark.net/midlow_range_gpus.html",
    "https://videocardbenchmark.net/low_end_gpus.html",
    "https://videocardbenchmark.net/common_gpus.html",
]


def _parse_chartlist(soup, url):
    """Parse PassMark's current <ul class="chartlist"> markup."""
    items = []
    for li in soup.select("ul.chartlist > li"):
        name_el = li.select_one(".prdname")
        if name_el is None:
            continue
        name = " ".join(name_el.get_text(" ", strip=True).split())
        if not name:
            continue
        score_el = li.select_one(".count")
        score = _clean_num(score_el.get_text(" ", strip=True)) if score_el else None
        if score is None:
            continue
        price_el = li.select_one(".price-neww")
        price = _clean_num(price_el.get_text(" ", strip=True)) if price_el else None
        pct_el = li.select_one(".index")
        pct = " ".join(pct_el.get_text(" ", strip=True).split()) if pct_el else None
        items.append(_gpu_row(name, score, price, pct, url))
    return items


def _parse_legacy_lines(lines, url):
    items = []
    i = 0
    n = len(lines)
    name_keywords = ("GeForce", "Radeon", "Arc ", "Quadro", "RTX", "GTX", "RX ", "Intel ", "Iris", "UHD", "Tesla", "FirePro", "FireGL")
    while i < n:
        l = lines[i]
        is_name = (any(k in l for k in name_keywords) and not l.startswith("(")
                   and not re.fullmatch(r"[\d,]+\*?", l) and not re.fullmatch(r"[\d,]+\.\d{2}\*?", l)
                   and "Average" not in l and "Price" not in l and "Videocard" not in l)
        if is_name:
            name = l
            j = i + 1
            pct = None
            if j < n and lines[j].startswith("("):
                pct = lines[j]; j += 1
            score = None
            if j < n and re.fullmatch(r"[\d,]+", lines[j]):
                score = _clean_num(lines[j]); j += 1
            price = None
            if j < n:
                pl = lines[j]
                if pl == "NA" or re.fullmatch(r"[\d,]+\.\d{2}\*?", pl):
                    price = _clean_num(pl); j += 1
            if score is not None:
                items.append(_gpu_row(name, score, price, pct, url))
                i = j
                continue
        i += 1
    return items


def _parse_tier_page(url):
    text = _fetch_text(url)
    soup = BeautifulSoup(text, "html.parser")
    items = _parse_chartlist(soup, url)
    if items:
        return items
    txt = soup.get_text("\n")
    lines = [l.strip() for l in txt.splitlines() if l.strip()]
    return _parse_legacy_lines(lines, url)


def scrape_gpus():
    all_items = []
    seen = set()
    failures = []
    for url in GPU_TIER_URLS:
        time.sleep(1)
        try:
            page_items = _parse_tier_page(url)
        except Exception as exc:
            failures.append(f"{url}: {exc}")
            continue
        if not page_items:
            failures.append(f"{url}: no GPU rows parsed")
            continue
        for it in page_items:
            if it["name"] in seen:
                continue
            seen.add(it["name"])
            if it["score"] and it["price"]:
                it["value"] = round(it["score"] / it["price"], 2)
            else:
                it["value"] = None
            all_items.append(it)
    if failures:
        raise RuntimeError("GPU scrape incomplete: " + "; ".join(failures))
    if not all_items:
        raise RuntimeError("GPU scrape returned no rows")
    stamp = datetime.now(timezone.utc).isoformat()
    for item in all_items:
        if item.get("price"):
            item["price_updated"] = stamp
    return all_items
