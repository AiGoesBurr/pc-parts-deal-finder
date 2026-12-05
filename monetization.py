"""Affiliate configuration, sponsored placements and revenue estimates."""

import json
import os
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def _json_env(name):
    raw = os.environ.get(name) or ""
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _float(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def affiliate_params(host):
    """Return configured query parameters for a retailer hostname.

    AFFILIATE_PARAMS is JSON such as:
      {"www.newegg.com": {"cm_mmc": "affiliate-_-pcparts-_-deals"}}
    Matching is by exact host or parent suffix.
    """
    host = str(host or "").lower()
    if not host:
        return {}
    configured = _json_env("AFFILIATE_PARAMS")
    for key, value in configured.items():
        key = str(key or "").lower().lstrip(".")
        if not key or not isinstance(value, dict):
            continue
        if host == key or host.endswith("." + key):
            return {
                str(name)[:80]: str(item)[:300]
                for name, item in value.items()
                if str(name).strip()
            }
    return {}


def apply_affiliate_params(url):
    parts = urlsplit(url)
    params = affiliate_params(parts.hostname or "")
    if not params:
        return url
    query = [
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key not in params
    ]
    query.extend(params.items())
    return urlunsplit((
        parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment
    ))


def revenue_summary(events, days=7):
    """Estimate affiliate revenue from aggregate outbound click counters.

    AFFILIATE_EPC is a JSON map of hostname to estimated earnings per click.
    It is an estimate, not a substitute for the affiliate network's report.
    """
    outbound = (events or {}).get("outbound") or {}
    epc_map = _json_env("AFFILIATE_EPC")
    rows = []
    total_clicks = 0
    total_revenue = 0.0
    for host, clicks in outbound.items():
        try:
            clicks = int(clicks)
        except (TypeError, ValueError):
            continue
        total_clicks += clicks
        epc = _float(epc_map.get(host))
        revenue = round(clicks * epc, 2) if epc is not None else None
        if revenue is not None:
            total_revenue += revenue
        rows.append({
            "retailer": host,
            "clicks": clicks,
            "epc": epc,
            "estimated_revenue": revenue,
        })
    rows.sort(key=lambda item: item["clicks"], reverse=True)
    return {
        "days": days,
        "clicks": total_clicks,
        "estimated_revenue": round(total_revenue, 2),
        "currency": "USD",
        "retailers": rows,
        "note": "Estimated from AFFILIATE_EPC, not a network settlement report.",
    }


def sponsored_deal():
    """A clearly labeled paid placement from environment configuration."""
    url = (os.environ.get("SPONSORED_DEAL_URL") or "").strip()
    title = " ".join((os.environ.get("SPONSORED_DEAL_TITLE") or "").split())[:240]
    if not url.startswith(("http://", "https://")) or not title:
        return None
    try:
        price = float(os.environ.get("SPONSORED_DEAL_PRICE") or "")
        if price <= 0:
            price = None
    except ValueError:
        price = None
    return {
        "title": title,
        "url": url,
        "price": price,
        "image": (os.environ.get("SPONSORED_DEAL_IMAGE") or "").strip() or None,
        "merchant": " ".join((os.environ.get("SPONSORED_DEAL_MERCHANT") or "Sponsored").split())[:100],
        "label": "Sponsored",
    }
