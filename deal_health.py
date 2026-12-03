"""Conservative outbound link checks for deal listings.

Retailers frequently block automated requests, so only 404/410 responses and
repeated connection failures are treated as dead. Everything else is recorded
as blocked/unknown and never hides a deal.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import tempfile
import time
from urllib.parse import urlsplit

import requests

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36 "
    "pcparts-deal-finder/1.0"
)
DEAD_STATUSES = {404, 410}
BLOCKED_STATUSES = {401, 403, 405, 429}
MAX_CONSECUTIVE_ERRORS = 3


def link_key(link):
    try:
        parts = urlsplit(link or "")
    except ValueError:
        return (link or "").strip().lower()
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = (parts.path or "").rstrip("/").lower()
    return host + path


def load(path):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(path, entries):
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(entries, handle, indent=0, sort_keys=True)
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def _check_one(url, timeout):
    # requests.Session is not documented as thread-safe, so each worker uses
    # its own short-lived session.
    try:
        with requests.Session() as session:
            response = session.get(
                url,
                timeout=timeout,
                allow_redirects=True,
                stream=True,
                headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*;q=0.8"},
            )
            status = response.status_code
            response.close()
    except requests.RequestException:
        return "error", None
    if status in DEAD_STATUSES:
        return "dead", status
    if 200 <= status < 400:
        return "alive", status
    if status in BLOCKED_STATUSES:
        return "blocked", status
    return "unknown", status


def check_deals(deals, previous=None, limit=40, workers=6, timeout=8, now=None):
    """Check a bounded sample and return (entries, summary).

    Deals already checked most recently are skipped so repeated runs gradually
    cover the whole feed instead of hammering the same links.
    """
    now = time.time() if now is None else now
    previous = dict(previous or {})
    unique = {}
    for deal in deals or []:
        if not isinstance(deal, dict):
            continue
        link = (deal.get("link") or "").strip()
        if not link.startswith(("http://", "https://")):
            continue
        key = link_key(link)
        if key and key not in unique:
            unique[key] = link
    ordered = sorted(
        unique.items(),
        key=lambda item: float((previous.get(item[0]) or {}).get("checked_at") or 0),
    )[: max(1, int(limit))]

    results = {}
    if ordered:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
            futures = {
                pool.submit(_check_one, link, timeout): key
                for key, link in ordered
            }
            for future in concurrent.futures.as_completed(futures):
                results[futures[future]] = future.result()

    entries = dict(previous)
    for key, link in ordered:
        status, http_status = results.get(key, ("error", None))
        old = entries.get(key) or {}
        entry = {
            "link": link,
            "status": status,
            "http_status": http_status,
            "checked_at": now,
            "last_ok": old.get("last_ok"),
            "first_dead": old.get("first_dead"),
            "errors": int(old.get("errors") or 0),
        }
        if status == "alive":
            entry["last_ok"] = now
            entry["first_dead"] = None
            entry["errors"] = 0
        elif status == "dead":
            entry["first_dead"] = old.get("first_dead") or now
        elif status == "error":
            entry["errors"] += 1
            if entry["errors"] >= MAX_CONSECUTIVE_ERRORS:
                entry["status"] = "dead"
                entry["first_dead"] = old.get("first_dead") or now
        entries[key] = entry

    # Keep the status file from growing without bound as deals age out.
    cutoff = now - 60 * 86400
    entries = {
        key: value for key, value in entries.items()
        if float((value or {}).get("checked_at") or 0) >= cutoff
    }
    counts = {"alive": 0, "dead": 0, "blocked": 0, "unknown": 0, "error": 0}
    for entry in entries.values():
        status = (entry or {}).get("status")
        if status in counts:
            counts[status] += 1
    summary = {
        "checked": len(ordered),
        "deals": len(unique),
        "counts": counts,
        "checked_at": now,
        "dead": [
            {"link": entry.get("link"), "first_dead": entry.get("first_dead")}
            for entry in entries.values()
            if (entry or {}).get("status") == "dead"
        ][:50],
    }
    return entries, summary
