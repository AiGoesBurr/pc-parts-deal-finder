"""Nightly live-site health check.

Checks sitemap URLs, internal links, deal cards, image proxy responses and
data freshness. Prints a compact report and exits non-zero on regressions.
"""
import argparse
import concurrent.futures
import json
import random
import time
from defusedxml import ElementTree as ET
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

PAGES = [
    "/", "/deals", "/category/cpu", "/category/prebuilt",
    "/part/cpu/amd-ryzen-7-9800x3d", "/build", "/compat",
    "/leaderboard", "/sources", "/version",
    "/uk", "/uk/category/cpu", "/de/category/cpu",
]
NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


def _get(session, url, timeout):
    try:
        return session.get(url, timeout=timeout, allow_redirects=True)
    except requests.RequestException as exc:
        return exc


def _edge_challenge(response):
    """Cloudflare bot challenges are not application failures."""
    return (
        isinstance(response, requests.Response)
        and response.status_code in (403, 429)
        and "challenge" in (response.headers.get("Cf-Mitigated") or "").lower()
    )


def _sitemap_urls(session, base, timeout):
    core, parts = [], []
    response = _get(session, base + "/sitemap.xml", timeout)
    if not isinstance(response, requests.Response) or response.status_code >= 400:
        return core, parts, [f"sitemap index failed: {response}"]
    errors = []
    try:
        root = ET.fromstring(response.content)
        children = [el.text for el in root.findall(f".//{NS}loc") if el.text]
    except ET.ParseError as exc:
        return core, parts, [f"sitemap index parse failed: {exc}"]
    for child in children:
        response = _get(session, child, timeout)
        if not isinstance(response, requests.Response) or response.status_code >= 400:
            errors.append(f"sitemap failed: {child} ({response})")
            continue
        try:
            root = ET.fromstring(response.content)
            urls = [el.text for el in root.findall(f".//{NS}loc") if el.text]
        except ET.ParseError as exc:
            errors.append(f"sitemap parse failed: {child}: {exc}")
            continue
        if "sitemap-parts" in child:
            parts.extend(urls)
        else:
            core.extend(urls)
    return core, parts, errors


def _internal_links(session, base, timeout):
    base_host = urlsplit(base).netloc
    seen = set()
    errors = []
    skipped = 0
    for page in PAGES:
        response = _get(session, base + page, timeout)
        if _edge_challenge(response):
            skipped += 1
            continue
        if not isinstance(response, requests.Response) or response.status_code >= 400:
            errors.append(f"page failed: {page} ({response})")
            continue
        soup = BeautifulSoup(response.text, "html.parser")
        for anchor in soup.select("a[href]"):
            url = urljoin(base + page, anchor["href"]).split("#")[0]
            if urlsplit(url).netloc != base_host:
                continue
            seen.add(url)
    return sorted(seen), errors, skipped


def _check_urls(session, urls, timeout, workers):
    failures = []
    skipped = 0
    lock = __import__("threading").Lock()

    def check(url):
        nonlocal skipped
        # /go is a signed outbound redirect. Retailers may block the health
        # checker even when the listing works for a normal browser.
        if urlsplit(url).path == "/go":
            return None
        response = _get(session, url, timeout)
        if _edge_challenge(response):
            with lock:
                skipped += 1
            return None
        if not isinstance(response, requests.Response):
            return url, f"request error: {response}"
        if response.status_code >= 400:
            return url, f"HTTP {response.status_code}"
        return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for result in pool.map(check, urls):
            if result:
                failures.append(result)
    return failures, skipped


def _check_freshness(session, base, timeout):
    failures = []
    skipped = 0
    health = _get(session, base + "/health", timeout)
    if _edge_challenge(health):
        skipped += 1
    elif not isinstance(health, requests.Response) or health.status_code != 200:
        failures.append(f"/health returned {getattr(health, 'status_code', health)}")
    else:
        payload = health.json()
        if payload.get("status") != "ok":
            failures.append(f"/health status is {payload.get('status')}")
        for region, status in (payload.get("region_status") or {}).items():
            if not status.get("fresh"):
                failures.append(f"region {region} cache is stale: {status}")
    status = _get(session, base + "/api/status", timeout)
    if _edge_challenge(status):
        skipped += 1
    elif not isinstance(status, requests.Response) or status.status_code != 200:
        failures.append(f"/api/status returned {getattr(status, 'status_code', status)}")
    else:
        updated = (status.json().get("deals") or {}).get("updated")
        if not updated:
            failures.append("deal feed has no timestamp")
        elif time.time() - float(updated) > 48 * 3600:
            failures.append(f"deal feed is stale: {updated}")
    return failures, skipped


def _deal_images(session, base, timeout, limit):
    response = _get(session, base + "/deals", timeout)
    if _edge_challenge(response):
        return [], [], 1
    if not isinstance(response, requests.Response) or response.status_code >= 400:
        return [], [f"/deals returned {getattr(response, 'status_code', response)}"], 0
    soup = BeautifulSoup(response.text, "html.parser")
    sources = [
        urljoin(base, img["src"])
        for img in soup.select("article.card img[src]")
        if "/api/deal-image" in img["src"]
    ]
    failures, checked, skipped = [], [], 0
    for url in sources[:limit]:
        response = _get(session, url, timeout)
        if _edge_challenge(response):
            skipped += 1
            continue
        checked.append(url)
        if not isinstance(response, requests.Response):
            failures.append(f"deal image request failed: {url} ({response})")
        elif response.status_code >= 400:
            failures.append(f"deal image HTTP {response.status_code}: {url}")
        elif not (response.headers.get("Content-Type") or "").startswith("image/"):
            failures.append(f"deal image is not an image: {url}")
    return checked, failures, skipped


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="https://pc-parts-an-deals.onrender.com")
    parser.add_argument("--max-urls", type=int, default=250,
                        help="part URLs to sample (0 with --all means every URL)")
    parser.add_argument("--all", action="store_true", help="check every sitemap URL")
    parser.add_argument("--timeout", type=float, default=20)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--deal-images", type=int, default=8)
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    session = requests.Session()
    session.headers.update({
        "User-Agent": "pcparts-site-health/1.0",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    })

    print(f"base: {base}")
    core, parts, failures = _sitemap_urls(session, base, args.timeout)
    print(f"sitemap: {len(core)} core, {len(parts)} part URLs")
    if not core or not parts:
        failures.append("sitemap is missing core or part URLs")

    links, link_errors, link_skipped = _internal_links(session, base, args.timeout)
    failures.extend(link_errors)
    print(f"internal links: {len(links)}")
    skipped = link_skipped

    if args.all or args.max_urls <= 0:
        sampled = parts
    else:
        sampled = random.Random(7).sample(parts, min(args.max_urls, len(parts)))
    print(f"checking {len(core) + len(sampled) + len(links)} URLs with {args.workers} workers")
    url_failures, url_skipped = _check_urls(
        session, sorted(set(core + sampled + links)), args.timeout, args.workers
    )
    failures.extend(url_failures)
    skipped += url_skipped
    freshness_failures, freshness_skipped = _check_freshness(
        session, base, args.timeout
    )
    failures.extend(freshness_failures)
    skipped += freshness_skipped
    checked_images, image_errors, image_skipped = _deal_images(
        session, base, args.timeout, args.deal_images
    )
    failures.extend(image_errors)
    skipped += image_skipped
    print(f"deal images: {len(checked_images)}")
    if skipped:
        print(f"edge challenge skipped {skipped} checks")

    if failures:
        print(f"FAIL: {len(failures)} issue(s)")
        for failure in failures[:100]:
            print(" -", failure)
        raise SystemExit(1)
    print("PASS")


if __name__ == "__main__":
    main()
