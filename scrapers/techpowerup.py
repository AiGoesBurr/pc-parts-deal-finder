import re
import requests
from bs4 import BeautifulSoup

import http_limits

UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}
BOT_CHECK_MARKERS = (
    "automated bot check in progress",
    "worker_challenge",
    "drag-captcha",
)


def is_bot_check_page(text):
    """True when TechPowerUp served its interactive bot-check page."""
    low = str(text or "").lower()
    return any(marker in low for marker in BOT_CHECK_MARKERS)


def _valid_row(name, cores, threads, socket, tdp):
    if not isinstance(name, str) or not name.strip():
        return False
    if not isinstance(cores, int) or cores <= 0 or cores > 256:
        return False
    if threads is not None and (not isinstance(threads, int) or threads < cores or threads > 512):
        return False
    if socket is not None and (not isinstance(socket, str) or len(socket) > 80):
        return False
    if tdp is not None and (not isinstance(tdp, int) or tdp < 0 or tdp > 2000):
        return False
    return True


def scrape_cpu_cores():
    url = "https://www.techpowerup.com/cpu-specs/"
    r = None
    try:
        r = requests.get(url, headers=UA, timeout=30, stream=True)
        r.raise_for_status()
        text = http_limits.read_text(r)
    finally:
        if r is not None:
            http_limits.close_response(r)
    if is_bot_check_page(text):
        raise RuntimeError(
            "TechPowerUp returned its automated bot check page; "
            "keeping the bundled CPU snapshot"
        )
    soup = BeautifulSoup(text, "html.parser")
    tables = soup.find_all("table")
    target = None
    for table in tables:
        header_text = " ".join(
            cell.get_text(" ", strip=True)
            for row in table.find_all("tr")[:2]
            for cell in row.find_all(["th", "td"])
        )
        if "Cores" in header_text and "Name" in header_text:
            target = table
            break
    if target is None:
        raise ValueError("TechPowerUp CPU table not found")
    rows = target.find_all("tr")
    columns = {"name": 0, "cores": 2, "socket": 4, "tdp": 7}
    for row in rows[:3]:
        labels = [c.get_text(" ", strip=True).lower() for c in row.find_all(["th", "td"])]
        if not (any("name" == label for label in labels) and any("cores" in label for label in labels)):
            continue
        found = {}
        for index, label in enumerate(labels):
            if label == "name":
                found["name"] = index
            elif "cores" in label:
                found["cores"] = index
            elif "socket" in label:
                found["socket"] = index
            elif label == "tdp" or label.startswith("tdp "):
                found["tdp"] = index
        if "name" in found and "cores" in found:
            columns.update(found)
            break
    out = []
    max_index = max(columns.values())
    for tr in rows:
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        if len(cells) <= max_index:
            continue
        name = cells[columns["name"]].strip()
        cores_field = cells[columns["cores"]].strip()  # "8 / 16"
        socket = cells[columns["socket"]].strip() if columns["socket"] < len(cells) else None
        tdp_field = cells[columns["tdp"]].strip() if columns["tdp"] < len(cells) else None
        cores = None
        threads = None
        m = re.match(r"(\d+)\s*/\s*(\d+)", cores_field)
        if m:
            cores = int(m.group(1))
            threads = int(m.group(2))
        elif cores_field.isdigit():
            cores = int(cores_field)
        tdp = None
        if tdp_field:
            mm = re.search(r"(\d+)", tdp_field)
            if mm:
                tdp = int(mm.group(1))
        if not _valid_row(name, cores, threads, socket, tdp):
            continue
        out.append({
            "name": name, "cores": cores, "threads": threads,
            "socket": socket, "tdp": tdp,
        })
    if not out:
        raise ValueError("TechPowerUp CPU table had no valid rows")
    return out
