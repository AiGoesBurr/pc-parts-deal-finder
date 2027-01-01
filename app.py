from dotenv import load_dotenv

load_dotenv()

import base64, copy, csv, gzip, io, json, os, logging, threading as _threading, time as _time, re as _re
logger = logging.getLogger("pcparts.app")
import hashlib
import hmac
import ipaddress
import math
import mimetypes
import secrets
import statistics
import unicodedata
from defusedxml import ElementTree as ET
from xml.sax.saxutils import escape as xml_escape
from collections import deque, OrderedDict
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from functools import lru_cache
from urllib.parse import parse_qsl, urlsplit, quote, urlencode, urlunsplit
from flask import Flask, g, render_template, request, jsonify, Response, redirect, url_for, has_request_context, abort, make_response

from cache import (
    get_data, cache_metadata, cache_info, get_price_history, is_scraping,
    REGION_CURRENCY, CURRENCY_SYMBOL, SUPPORTED_REGIONS,
    variant_key as part_variant_key, _variant_key as cache_variant_key,
)
from images import find_photo, verified_image_url, verified_image_info
import og_image as og_render
import alerts as alert_store
import deal_store
import deal_reports
import deal_images
import deal_health
import deal_verify
import http_limits
import analytics
import newsletter as newsletter_store
import accounts as account_store
import mailer
import push as push_store
import retailer_api
import monetization
import newegg_quote
from ranking import (
    USED_RE as RANKING_USED_RE,
    is_eligible, is_current_storage, is_current_psu, is_consumer_memory,
    board_ram_type, cpu_socket, cpu_model_key, gpu_model_key,
)
from autobuild import build_within_budget
from deal_text import parse_price

mimetypes.add_type("image/webp", ".webp")
app = Flask(__name__)
STATIC_MAX_AGE = 31536000
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = STATIC_MAX_AGE
# Public JSON and form endpoints never need large bodies. This bounds memory
# use from oversized posts before Flask parses them.
app.config["MAX_CONTENT_LENGTH"] = 256 * 1024


def _allowed_request_hosts():
    """Hosts accepted in the Host header for canonical/sitemap safety."""
    hosts = {"localhost", "127.0.0.1", "::1"}
    configured = False
    for value in (os.environ.get("SITE_URL"), os.environ.get("ALERT_BASE_URL")):
        if not value:
            continue
        try:
            host = (urlsplit(value).hostname or "").lower().rstrip(".")
        except ValueError:
            continue
        if not host:
            continue
        configured = True
        hosts.add(host)
        hosts.add(host[4:] if host.startswith("www.") else "www." + host)
    return hosts, configured


@app.before_request
def _validate_host():
    raw_host = request.host or ""
    if (not raw_host
            or any(ch in raw_host for ch in "@\\/?#")
            or any(ord(ch) <= 32 or ord(ch) == 127 for ch in raw_host)):
        abort(400)
    try:
        host = (urlsplit("//" + raw_host).hostname or "").lower().rstrip(".")
    except ValueError:
        abort(400)
    allowed, configured = _allowed_request_hosts()
    if host in allowed:
        return None
    if (not configured and request.path.startswith(
            ("/account", "/alerts", "/api/alerts", "/newsletter"))):
        # Never generate emailed links from an attacker-controlled Host.
        abort(400)
    if host.endswith(".onrender.com") and not configured:
        return None
    if host.endswith(".onrender.com") and configured and request.path == "/health":
        # Render's own health probe may use the onrender host; never allow
        # direct origin traffic on the public API/pages to bypass Cloudflare.
        return None
    abort(400)

def _as_datetime(value):
    """Best-effort conversion of epoch seconds, ISO strings and RSS dates."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _age_days(value, now=None):
    """Return the age of a timestamp in days, or None when it is unknown."""
    dt = _as_datetime(value)
    if not dt:
        return None
    now = now or datetime.now(timezone.utc)
    return max(0.0, (now - dt).total_seconds() / 86400)


@app.template_filter("num")
def num_filter(value, decimals=2):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return value if value not in (None, "") else ""
    if abs(number - round(number)) < 1e-9:
        decimals = 0
    return f"{number:,.{decimals}f}"


@app.template_filter("money")
def money_filter(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    symbol = getattr(g, "currency_symbol", None) or "$"
    return f"{symbol}{num_filter(number, 2)}"


@app.template_filter("ago")
def ago_filter(value):
    dt = _as_datetime(value)
    if not dt:
        return value or ""
    seconds = max(0, (datetime.now(timezone.utc) - dt).total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        hours = int(seconds // 3600)
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = int(seconds // 86400)
    if days < 30:
        return f"{days} day{'s' if days != 1 else ''} ago"
    return dt.strftime("%b %d, %Y")


@lru_cache(maxsize=100000)
def part_slug(name):
    """Stable, readable URL slug for a part name.

    Long names get a short hash suffix so two products that share the first
    80 characters do not collapse onto the same page.
    """
    text = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode("ascii")
    slug = _re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if len(slug) > 80:
        digest = hashlib.sha1(
            str(name).encode("utf-8", "surrogatepass"), usedforsecurity=False
        ).hexdigest()[:6]
        slug = slug[:72].rstrip("-") + "-" + digest
    return slug or "part"


app.jinja_env.filters["part_slug"] = part_slug

BUY_SUFFIX = {
    "storage": " SSD hard drive",
    "memory": " RAM memory",
    "psu": " power supply",
    "case": " PC case",
    "cooler": " CPU cooler",
    "motherboard": " motherboard",
    "monitor": " monitor",
    "keyboard": " keyboard",
    "mouse": " mouse",
    "headphones": " headphones",
    "network": " wifi adapter",
    "ups": " UPS battery backup",
    "sound": " sound card",
    "webcam": " webcam",
    "speakers": " computer speakers",
    "external_storage": " external hard drive",
    "router": " router",
    "thermal_paste": " thermal paste",
    "surge_protector": " surge protector",
    "cpu": " CPU processor",
    "gpu": " graphics card",
}
PART_BUILD_CATS = {"cpu", "gpu", "memory", "storage", "psu", "motherboard", "case", "cooler"}

_RATE_LOCK = _threading.Lock()
_RATE_BUCKETS = OrderedDict()
RATE_BUCKETS_MAX = 5000
IMAGE_PROXY_MAX_CONCURRENCY = 1
BATCH_JOB_MAX_CONCURRENCY = 1
_IMAGE_PROXY_SLOTS = _threading.BoundedSemaphore(IMAGE_PROXY_MAX_CONCURRENCY)
_BATCH_JOB_SLOTS = _threading.BoundedSemaphore(BATCH_JOB_MAX_CONCURRENCY)
# Public live-quote traffic must not consume the single slot reserved for
# token-authenticated alert/newsletter/push/price-check jobs.
_QUOTE_SLOTS = _threading.BoundedSemaphore(BATCH_JOB_MAX_CONCURRENCY)
HEALTH_CACHE_MAX_AGE_HOURS = 24
_CSP_LOCK = _threading.Lock()
_CSP_REPORTS = deque(maxlen=200)
_CSP_STATS = {"count": 0, "last": None}
APP_STARTED_AT = _time.time()
APP_VERSION = os.environ.get("APP_VERSION", "1.0.0")
_LATENCY_LOCK = _threading.Lock()
_LATENCY_SAMPLES = deque(maxlen=2000)
LATENCY_WINDOW_SECONDS = 3600
_VITALS_LOCK = _threading.Lock()
_VITALS = {
    "LCP": deque(maxlen=1000),
    "CLS": deque(maxlen=1000),
    "FCP": deque(maxlen=1000),
    "TTFB": deque(maxlen=1000),
}
VITALS_WINDOW_SECONDS = 86400
VITAL_NAMES = set(_VITALS)


def _finite_float(value, default=None):
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


def _percentile(values, pct):
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((pct / 100) * (len(ordered) - 1)))))
    return round(ordered[index], 2)


def _latency_summary():
    now = _time.time()
    with _LATENCY_LOCK:
        entries = list(_LATENCY_SAMPLES)
    values = []
    for entry in entries:
        if isinstance(entry, (tuple, list)) and len(entry) >= 2:
            at, value = entry[0], entry[1]
        else:
            at, value = now, entry
        if _finite_float(at) is None or _finite_float(value) is None:
            continue
        if now - float(at) <= LATENCY_WINDOW_SECONDS:
            values.append(float(value))
    return {
        "samples": len(values),
        "p50_ms": _percentile(values, 50),
        "p95_ms": _percentile(values, 95),
        "p99_ms": _percentile(values, 99),
        "window_seconds": LATENCY_WINDOW_SECONDS,
    }


def _vitals_summary():
    now = _time.time()
    summary = {}
    with _VITALS_LOCK:
        for name, entries in _VITALS.items():
            values = []
            clients = set()
            for entry in list(entries):
                if isinstance(entry, (tuple, list)) and len(entry) >= 3:
                    at, value, client = entry[0], entry[1], entry[2]
                elif isinstance(entry, (tuple, list)) and len(entry) == 2:
                    at, value, client = now, entry[0], entry[1]
                else:
                    at, value, client = now, entry, ""
                if _finite_float(at) is None or _finite_float(value) is None:
                    continue
                if now - float(at) > VITALS_WINDOW_SECONDS:
                    continue
                values.append(float(value))
                clients.add(client)
            summary[name] = {
                "samples": len(values),
                "p75": _percentile(values, 75),
                "clients": len(clients),
                "window_seconds": VITALS_WINDOW_SECONDS,
            }
    return summary


_CLOUDFLARE_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22",
        "103.31.4.0/22", "141.101.64.0/18", "108.162.192.0/18",
        "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22",
        "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
        "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
        "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32",
        "2405:b500::/32", "2405:8100::/32", "2a06:98c0::/29",
        "2c0f:f248::/32",
    )
)


def _peer_is_trusted_proxy():
    """True only for loopback (cloudflared) or Cloudflare's published ranges."""
    raw = request.remote_addr or ""
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if address.is_loopback:
        return True
    return any(
        address.version == network.version and address in network
        for network in _CLOUDFLARE_NETWORKS
    )


def _header_ip(name):
    value = (request.headers.get(name) or "").strip()
    if not value:
        return None
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def _client_ip():
    """Return the edge-reported client IP only for Cloudflare-proxied requests.

    Cloudflare always adds CF-Ray to proxied requests. A direct caller that
    merely rotates CF-Connecting-IP/True-Client-IP must not get a fresh rate
    limit bucket. X-Forwarded-For is still deliberately ignored because its
    first value is caller-controlled.
    """
    if request.headers.get("CF-Ray") and _peer_is_trusted_proxy():
        for header in ("CF-Connecting-IP", "True-Client-IP"):
            ip = _header_ip(header)
            if ip:
                return ip
    return request.remote_addr or "unknown"


def _rate_limited(name, limit, window=60):
    """Small per-client sliding-window limiter for the public JSON APIs."""
    if limit <= 0:
        return 0
    client = _client_ip()
    key = (name, client)
    now = _time.monotonic()
    with _RATE_LOCK:
        bucket = _RATE_BUCKETS.get(key)
        if bucket is None:
            bucket = _RATE_BUCKETS[key] = deque()
        else:
            _RATE_BUCKETS.move_to_end(key)
        while bucket and now - bucket[0] > window:
            bucket.popleft()
        # Bound memory even when every bucket is active. Evicting the oldest
        # client may reset its window under extreme cardinality, but that is
        # preferable to an unbounded dict.
        while len(_RATE_BUCKETS) > RATE_BUCKETS_MAX:
            _RATE_BUCKETS.popitem(last=False)
        if len(bucket) >= limit:
            retry = max(1, int(window - (now - bucket[0])))
            return retry
        bucket.append(now)
    return 0


def _rate_response(retry):
    return jsonify({"error": "rate limited", "retry_after": retry}), 429, {"Retry-After": str(retry)}


def _token_equal(stored, supplied):
    """Constant-time comparison that accepts arbitrary user-supplied text."""
    left, right = str(stored or ""), str(supplied or "")
    if not left or not right:
        return False
    try:
        return secrets.compare_digest(left.encode("utf-8"), right.encode("utf-8"))
    except (TypeError, ValueError, UnicodeEncodeError):
        return False


_CSP_CONTROL_RE = _re.compile(r"[\x00-\x1f\x7f]+")


def _clean_report_text(value, limit):
    text = _CSP_CONTROL_RE.sub(" ", str(value or "")).strip()
    return text[:limit]


def _clean_report_uri(value, limit=300):
    text = _clean_report_text(value, 2000)
    if not text:
        return ""
    try:
        parts = urlsplit(text)
        if parts.query or parts.fragment:
            text = urlunsplit(
                (parts.scheme, parts.netloc, parts.path, "", "")
            )
    except ValueError:
        pass
    return text[:limit]


@app.route("/api/csp-report", methods=["POST"])
def csp_report():
    """Collect browser CSP violations without letting the log grow unbounded."""
    if _rate_limited("csp_report", 60):
        return "", 204
    raw = request.get_data(cache=False, as_text=True)[:4096]
    entry = {"at": _time.time(), "directive": "", "blocked": "", "document": ""}
    try:
        payload = json.loads(raw) if raw else {}
        if not isinstance(payload, dict):
            return "", 204
        report = payload.get("csp-report") or payload
        if not isinstance(report, dict):
            return "", 204
        entry.update({
            "directive": _clean_report_text(
                report.get("violated-directive")
                or report.get("effective-directive") or "", 120),
            "blocked": _clean_report_uri(report.get("blocked-uri") or "", 300),
            "document": _clean_report_uri(report.get("document-uri") or "", 300),
        })
    except (TypeError, ValueError):
        entry["blocked"] = _clean_report_text(raw, 300)
    with _CSP_LOCK:
        _CSP_STATS["count"] += 1
        _CSP_STATS["last"] = entry["at"]
        _CSP_REPORTS.append(entry)
    if raw:
        logger.warning(
            "csp report: directive=%s blocked=%s document=%s",
            entry["directive"], entry["blocked"], entry["document"],
        )
    return "", 204


@app.route("/api/csp-summary")
def csp_summary():
    expected = os.environ.get("CSP_REPORT_TOKEN")
    if not expected:
        return jsonify({"error": "not configured"}), 404
    token = request.headers.get("X-CSP-Token") or ""
    if not _token_equal(token, expected):
        return jsonify({"error": "forbidden"}), 403
    now = _time.time()
    with _CSP_LOCK:
        recent = [r for r in _CSP_REPORTS if now - r["at"] <= 3600]
        payload = {
            "total": _CSP_STATS["count"],
            "last_report": _CSP_STATS["last"],
            "reports_1h": len(recent),
            "recent": list(recent)[-50:],
        }
    return jsonify(payload)


def _vitals_authorised():
    expected = os.environ.get("RUM_TOKEN") or os.environ.get("CSP_REPORT_TOKEN")
    if not expected:
        return False
    token = request.headers.get("X-RUM-Token") or ""
    return _token_equal(token, expected)


@app.route("/api/vitals", methods=["POST"])
def api_vitals():
    """Accept a small, bounded sample from the browser performance API."""
    if _rate_limited("vitals", 120):
        return "", 204
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return "", 204
    name = str(payload.get("name") or "").upper()
    if name not in VITAL_NAMES:
        return "", 204
    value = _finite_float(payload.get("value"))
    if value is None or not (0 <= value <= 600_000):
        return "", 204
    client_key = hashlib.sha256(
        (_client_ip() or "unknown").encode("utf-8")
    ).hexdigest()[:16]
    with _VITALS_LOCK:
        _VITALS[name].append((_time.time(), value, client_key))
    return "", 204


@app.route("/api/vitals-summary")
def api_vitals_summary():
    if not _vitals_authorised():
        return jsonify({"error": "forbidden"}), 403
    return jsonify({
        "vitals": _vitals_summary(),
        "latency": _latency_summary(),
    })


def _git_commit_from_files(repo_dir):
    """Best-effort commit lookup for normal checkouts and linked worktrees."""
    git_path = os.path.join(repo_dir, ".git")
    try:
        if os.path.isfile(git_path):
            with open(git_path, encoding="utf-8") as handle:
                first = handle.readline().strip()
            if not first.startswith("gitdir:"):
                return ""
            git_dir = first[len("gitdir:"):].strip()
            if not git_dir:
                return ""
            if not os.path.isabs(git_dir):
                git_dir = os.path.join(repo_dir, git_dir)
        else:
            git_dir = git_path
        git_dir = os.path.abspath(git_dir)
        common_dir = git_dir
        commondir_file = os.path.join(git_dir, "commondir")
        if os.path.isfile(commondir_file):
            with open(commondir_file, encoding="utf-8") as handle:
                common = handle.read().strip()
            if common:
                common_dir = (
                    os.path.abspath(common) if os.path.isabs(common)
                    else os.path.abspath(os.path.join(git_dir, common))
                )
        head_file = os.path.join(git_dir, "HEAD")
        if not os.path.isfile(head_file):
            head_file = os.path.join(common_dir, "HEAD")
        with open(head_file, encoding="utf-8") as handle:
            head = handle.read().strip()
        if not head.startswith("ref: "):
            return head[:12] if _re.fullmatch(r"[0-9a-fA-F]{7,40}", head) else ""
        ref = head[5:].strip()
        if (
            not ref
            or ".." in ref
            or ref.startswith(("/", "\\"))
            or "\\" in ref
            or not _re.fullmatch(r"[A-Za-z0-9._/-]+", ref)
        ):
            return ""
        for base in (git_dir, common_dir):
            ref_path = os.path.join(base, *ref.split("/"))
            if os.path.isfile(ref_path):
                with open(ref_path, encoding="utf-8") as handle:
                    value = handle.read().strip()
                if _re.fullmatch(r"[0-9a-fA-F]{7,40}", value):
                    return value[:12]
        packed = os.path.join(common_dir, "packed-refs")
        if os.path.isfile(packed):
            with open(packed, encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line or line.startswith(("#", "^")):
                        continue
                    parts = line.split(None, 1)
                    if (
                        len(parts) == 2
                        and parts[1] == ref
                        and _re.fullmatch(r"[0-9a-fA-F]{7,40}", parts[0])
                    ):
                        return parts[0][:12]
    except OSError:
        pass
    return ""


def _resolve_app_commit():
    commit = (
        os.environ.get("RENDER_GIT_COMMIT")
        or os.environ.get("GIT_COMMIT")
        or os.environ.get("SOURCE_VERSION")
        or ""
    ).strip()
    if not commit or commit.lower() == "unknown":
        commit = _git_commit_from_files(
            os.path.dirname(os.path.abspath(__file__))
        )
    return commit or "unknown"


# Capture once at process start. Reading git HEAD on every request made a
# restarted-but-old process claim the newest commit after a deploy.
APP_COMMIT = _resolve_app_commit()


@app.route("/version")
def version():
    return jsonify({
        "version": APP_VERSION,
        "commit": APP_COMMIT,
        "region": _region(),
        "started_at": datetime.fromtimestamp(APP_STARTED_AT, tz=timezone.utc).isoformat(),
        "uptime_seconds": round(_time.time() - APP_STARTED_AT, 1),
        "deals_updated": _deals_cache.get("at"),
    })


# Retailer search links per region. Only well-known, stable search URLs are
# listed; Google Shopping fills the gap where a local retailer URL is not
# guaranteed to be stable. "cls" maps to a Bootstrap button style.
RETAILERS = {
    "us": [
        {"name": "Amazon", "url": "https://www.amazon.com/s?k={q}", "cls": "primary"},
        {"name": "Newegg", "url": "https://www.newegg.com/p/pl?d={q}", "cls": "success"},
        {"name": "B&H", "url": "https://www.bhphotovideo.com/c/search?Ntt={q}", "cls": "info"},
        {"name": "Best Buy", "url": "https://www.bestbuy.com/site/searchpage.jsp?st={q}", "cls": "warning"},
        {"name": "Micro Center", "url": "https://www.microcenter.com/search/search_results.aspx?Ntt={q}", "cls": "secondary"},
    ],
    "uk": [
        {"name": "Amazon UK", "url": "https://www.amazon.co.uk/s?k={q}", "cls": "primary"},
        {"name": "eBay UK", "url": "https://www.ebay.co.uk/sch/i.html?_nkw={q}", "cls": "secondary"},
        {"name": "Google Shopping", "url": "https://www.google.com/search?tbm=shop&gl=uk&hl=en&q={q}", "cls": "light"},
    ],
    "ca": [
        {"name": "Amazon CA", "url": "https://www.amazon.ca/s?k={q}", "cls": "primary"},
        {"name": "Newegg CA", "url": "https://www.newegg.ca/p/pl?d={q}", "cls": "success"},
        {"name": "eBay CA", "url": "https://www.ebay.ca/sch/i.html?_nkw={q}", "cls": "secondary"},
        {"name": "Google Shopping", "url": "https://www.google.com/search?tbm=shop&gl=ca&hl=en&q={q}", "cls": "light"},
    ],
    "au": [
        {"name": "Amazon AU", "url": "https://www.amazon.com.au/s?k={q}", "cls": "primary"},
        {"name": "eBay AU", "url": "https://www.ebay.com.au/sch/i.html?_nkw={q}", "cls": "secondary"},
        {"name": "Google Shopping", "url": "https://www.google.com/search?tbm=shop&gl=au&hl=en&q={q}", "cls": "light"},
    ],
    "de": [
        {"name": "Amazon DE", "url": "https://www.amazon.de/s?k={q}", "cls": "primary"},
        {"name": "eBay DE", "url": "https://www.ebay.de/sch/i.html?_nkw={q}", "cls": "secondary"},
        {"name": "Google Shopping", "url": "https://www.google.com/search?tbm=shop&gl=de&hl=de&q={q}", "cls": "light"},
    ],
    "fr": [
        {"name": "Amazon FR", "url": "https://www.amazon.fr/s?k={q}", "cls": "primary"},
        {"name": "eBay FR", "url": "https://www.ebay.fr/sch/i.html?_nkw={q}", "cls": "secondary"},
        {"name": "Google Shopping", "url": "https://www.google.com/search?tbm=shop&gl=fr&hl=fr&q={q}", "cls": "light"},
    ],
    "es": [
        {"name": "Amazon ES", "url": "https://www.amazon.es/s?k={q}", "cls": "primary"},
        {"name": "eBay ES", "url": "https://www.ebay.es/sch/i.html?_nkw={q}", "cls": "secondary"},
        {"name": "Google Shopping", "url": "https://www.google.com/search?tbm=shop&gl=es&hl=es&q={q}", "cls": "light"},
    ],
    "it": [
        {"name": "Amazon IT", "url": "https://www.amazon.it/s?k={q}", "cls": "primary"},
        {"name": "eBay IT", "url": "https://www.ebay.it/sch/i.html?_nkw={q}", "cls": "secondary"},
        {"name": "Google Shopping", "url": "https://www.google.com/search?tbm=shop&gl=it&hl=it&q={q}", "cls": "light"},
    ],
    "in": [
        {"name": "Amazon IN", "url": "https://www.amazon.in/s?k={q}", "cls": "primary"},
        {"name": "Google Shopping", "url": "https://www.google.com/search?tbm=shop&gl=in&hl=en&q={q}", "cls": "light"},
    ],
    "nz": [
        {"name": "Amazon AU", "url": "https://www.amazon.com.au/s?k={q}", "cls": "primary"},
        {"name": "Mighty Ape", "url": "https://www.mightyape.co.nz/search?q={q}", "cls": "success"},
        {"name": "Google Shopping", "url": "https://www.google.com/search?tbm=shop&gl=nz&hl=en&q={q}", "cls": "light"},
    ],
    "ie": [
        {"name": "Amazon IE", "url": "https://www.amazon.ie/s?k={q}", "cls": "primary"},
        {"name": "eBay IE", "url": "https://www.ebay.ie/sch/i.html?_nkw={q}", "cls": "secondary"},
        {"name": "Google Shopping", "url": "https://www.google.com/search?tbm=shop&gl=ie&hl=en&q={q}", "cls": "light"},
    ],
    "be": [
        {"name": "Amazon BE", "url": "https://www.amazon.com.be/s?k={q}", "cls": "primary"},
        {"name": "eBay BE", "url": "https://www.ebay.be/sch/i.html?_nkw={q}", "cls": "secondary"},
        {"name": "Google Shopping", "url": "https://www.google.com/search?tbm=shop&gl=be&hl=nl&q={q}", "cls": "light"},
    ],
    "se": [
        {"name": "Amazon SE", "url": "https://www.amazon.se/s?k={q}", "cls": "primary"},
        {"name": "Komplett SE", "url": "https://www.komplett.se/search?q={q}", "cls": "success"},
        {"name": "Google Shopping", "url": "https://www.google.com/search?tbm=shop&gl=se&hl=sv&q={q}", "cls": "light"},
    ],
}


@app.after_request
def _gzip_response(response):
    try:
        accept = (request.headers.get("Accept-Encoding") or "")
    except Exception:
        accept = ""
    if "gzip" not in accept.lower():
        return response
    if response.status_code >= 400 or response.direct_passthrough:
        return response
    ctype = (response.mimetype or "")
    if not (ctype.startswith("text/") or ctype in ("application/json", "application/javascript", "image/svg+xml", "application/xml")):
        return response
    data = response.get_data()
    if not data or len(data) < 500:
        return response
    gz = gzip.compress(data, compresslevel=6)
    response.set_data(gz)
    response.headers["Content-Encoding"] = "gzip"
    response.headers["Content-Length"] = str(len(gz))
    response.headers["Vary"] = "Accept-Encoding"
    return response

@app.after_request
def _persist_region(response):
    """Remember the chosen region so internal links keep the same market."""
    try:
        wanted = request.args.get("region")
        if wanted not in REGION_CURRENCY:
            prefix_region = (getattr(g, "region_prefix", "") or "").lstrip("/")
            wanted = prefix_region if prefix_region in REGION_CURRENCY else None
        if wanted in REGION_CURRENCY:
            response.set_cookie(
                "region", wanted, max_age=365 * 86400,
                samesite="Lax", secure=_request_is_https(),
            )
    except Exception:
        pass
    return response


@app.before_request
def _limit_request_body():
    """Reject oversized bodies before any route or parser reads them."""
    limit = app.config.get("MAX_CONTENT_LENGTH")
    if limit and request.content_length and request.content_length > limit:
        abort(413)


@app.before_request
def _new_csp_nonce():
    g.csp_nonce = secrets.token_urlsafe(16)
    g.request_started = _time.perf_counter()
    g.region_prefix = request.environ.get("app.region_prefix", "")
    if g.region_prefix == "/us" and request.method in ("GET", "HEAD"):
        target = request.path
        if request.query_string:
            target += "?" + request.query_string.decode("latin-1")
        return redirect(target, code=301)
    # Old ?region= links, including links generated on a regional page, should
    # land on the path-based URL for the requested market exactly once.
    if (request.method in ("GET", "HEAD")
            and not request.path.startswith(
                ("/api/", "/static/", "/sitemap", "/export/", "/sw.js")
            )):
        current = g.region_prefix.lstrip("/") or "us"
        wanted = request.args.get("region")
        if wanted in REGION_CURRENCY and wanted != current:
            args = request.args.to_dict(flat=False)
            args.pop("region", None)
            target = _region_path(wanted) + request.path
            if args:
                target += "?" + urlencode(args, doseq=True)
            return redirect(target, code=301)
    return None


@app.after_request
def _record_latency(response):
    started = getattr(g, "request_started", None)
    if started is not None:
        elapsed_ms = (_time.perf_counter() - started) * 1000
        # Sitemaps and asset/beacon endpoints are not user-facing page latency.
        # Ignore the first minute after a deploy; Render cold starts would
        # otherwise dominate the p95 until the instance warms up.
        if (_time.time() - APP_STARTED_AT >= 60
                and not request.path.startswith((
                    "/static/", "/sitemap", "/health", "/version", "/robots.txt",
                    "/ads.txt", "/api/placeholder", "/api/vitals",
                ))):
            with _LATENCY_LOCK:
                _LATENCY_SAMPLES.append((_time.time(), elapsed_ms))
        response.headers.setdefault("Server-Timing", f"app;dur={elapsed_ms:.1f}")
    return response


@app.after_request
def _edge_cache_headers(response):
    """Give Cloudflare a safe cache policy for anonymous, nonce-free data.

    HTML pages carry a per-request CSP nonce, so they are intentionally not
    marked cacheable here. Static assets, RSS, sitemaps and region-explicit JSON
    data are safe to cache at the edge.
    """
    if (request.method == "GET" and response.status_code == 200
            and request.path == "/static/manifest.json"):
        response.headers["Cache-Control"] = "public, max-age=300, must-revalidate"
    if request.path.startswith("/api/") and response.status_code >= 400:
        # Never let Cloudflare cache an API error such as a transient 404.
        response.headers["Cache-Control"] = "no-store"
        return response
    if request.method != "GET" or response.status_code != 200:
        return response
    path = request.path
    region_explicit = request.args.get("region") in REGION_CURRENCY
    cacheable_data = (
        region_explicit
        and (
            path.startswith("/api/data/")
            or path.startswith("/api/meta/")
            or path.startswith("/api/build-parts/")
            or path.startswith("/api/compare-parts/")
        )
    )
    cacheable_public = (
        path == "/deals.rss"
        or path.startswith("/sitemap")
        or path == "/robots.txt"
    )
    if cacheable_data:
        if path.startswith("/api/build-parts/"):
            response.headers.setdefault(
                "Cache-Control",
                "public, max-age=300, s-maxage=1800, stale-while-revalidate=3600",
            )
        else:
            response.headers.setdefault(
                "Cache-Control",
                "public, max-age=300, s-maxage=900, stale-while-revalidate=1800",
            )
    elif cacheable_public:
        response.headers.setdefault(
            "Cache-Control",
            "public, max-age=60, s-maxage=300, stale-while-revalidate=900",
        )
    return response


@app.after_request
def _account_api_headers(response):
    if request.path in ("/api/account", "/api/account/state"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Robots-Tag"] = "noindex"
        response.headers["Referrer-Policy"] = "no-referrer"
        vary = response.headers.get("Vary")
        if vary:
            parts = {item.strip() for item in vary.split(",") if item.strip()}
            if "Cookie" not in parts:
                response.headers["Vary"] = vary + ", Cookie"
        else:
            response.headers["Vary"] = "Cookie"
    return response


@app.after_request
def _security_headers(response):
    """Security headers plus a nonce-based CSP.

    Inline <script>/<style> elements carry the request nonce. Style attributes
    stay allowed because Google advertising injects them at runtime; script
    and style elements remain locked down, and no event handler attributes are
    permitted.
    """
    nonce = getattr(g, "csp_nonce", "")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    response.headers.setdefault(
        "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
    )
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'none'; "
        f"script-src 'self' 'nonce-{nonce}' https://cdn.jsdelivr.net "
        "https://www.googletagmanager.com https://www.google-analytics.com "
        "https://www.googleadservices.com https://googleads.g.doubleclick.net "
        "https://pagead2.googlesyndication.com https://*.googlesyndication.com; "
        f"script-src-elem 'self' 'nonce-{nonce}' https://cdn.jsdelivr.net "
        "https://www.googletagmanager.com https://www.google-analytics.com "
        "https://www.googleadservices.com https://googleads.g.doubleclick.net "
        "https://pagead2.googlesyndication.com https://*.googlesyndication.com; "
        f"style-src 'self' 'nonce-{nonce}' https://cdn.jsdelivr.net; "
        f"style-src-elem 'self' 'nonce-{nonce}' https://cdn.jsdelivr.net; "
        "style-src-attr 'unsafe-inline'; "
        "img-src 'self' data: https:; "
        "connect-src 'self' https://cdn.jsdelivr.net "
        "https://www.googletagmanager.com https://www.google-analytics.com "
        "https://*.google-analytics.com https://*.analytics.google.com "
        "https://www.googleadservices.com https://stats.g.doubleclick.net "
        "https://www.google.com "
        "https://pagead2.googlesyndication.com https://*.doubleclick.net "
        "https://*.googlesyndication.com https://*.adtrafficquality.google; "
        "font-src 'self' https://cdn.jsdelivr.net; "
        "frame-src https://googleads.g.doubleclick.net "
        "https://www.googletagmanager.com https://www.google-analytics.com "
        "https://*.google-analytics.com https://*.doubleclick.net "
        "https://*.googlesyndication.com "
        "https://*.adtrafficquality.google https://www.google.com; "
        "manifest-src 'self'; worker-src 'self'; media-src 'self'; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'; "
        "object-src 'none'; report-uri /api/csp-report",
    )
    response.headers.setdefault(
        "Cross-Origin-Opener-Policy", "same-origin-allow-popups"
    )
    if request.path.startswith("/api/og/"):
        response.headers.setdefault("Cross-Origin-Resource-Policy", "cross-origin")
    else:
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    return response


@app.after_request
def _prefix_region_links(response):
    """Keep internal links inside the active regional URL space."""
    prefix = _region_path(_region()) if has_request_context() else ""
    if not prefix or response.mimetype != "text/html" or response.direct_passthrough:
        return response
    html = response.get_data(as_text=True)
    if not html:
        return response

    def repl(match):
        attr, path = match.group(1), match.group(2)
        if path.startswith(("//", prefix + "/", prefix + "?")):
            return match.group(0)
        if path == prefix:
            return match.group(0)
        if path.startswith(("/static/", "/api/", "/sitemap", "/robots.txt",
                            "/sw.js", "/manifest", "/favicon")):
            return match.group(0)
        if _re.search(r"[?&]region=[a-z]{2}(?:&|$)", path):
            return match.group(0)
        return f'{attr}="{prefix}{path}"'

    html = _re.sub(r'\b(href|action)="(/[^"]*)"', repl, html)
    html = html.replace(
        'window.location.href = "/compare',
        f'window.location.href = "{prefix}/compare',
    )
    response.set_data(html)
    return response


def _available_regions():
    data_dir = os.path.join(os.path.dirname(__file__), "data")
    regions = []
    for region in SUPPORTED_REGIONS:
        if (os.path.exists(os.path.join(data_dir, f"cache_{region}.json"))
                or os.path.exists(os.path.join(data_dir, f"cache_{region}.json.gz"))):
            regions.append(region)
    return regions


@app.context_processor
def inject_region():
    if has_request_context():
        reg = _region()
    else:
        reg = "us"
    cache = get_data(region=reg)
    sym = "$"
    saved_ts = None
    if cache:
        sym = cache.get("_currency_symbol", "$")
        saved_ts = cache.get("_saved_at")
    override_symbol = getattr(g, "currency_symbol_override", None)
    if override_symbol:
        sym = override_symbol
    is_local = has_request_context() and request.remote_addr in ("127.0.0.1", "::1", "localhost")
    g.currency_symbol = sym
    available_regions = _available_regions()
    age_days = None
    if saved_ts:
        age_days = max(0.0, (_time.time() - float(saved_ts)) / 86400)
    region_available = reg in available_regions
    noindex = (
        not region_available
        or request.endpoint is None
        or request.endpoint in (
            "search", "watchlist", "savedbuilds", "account_page",
            "account_login", "account_verify", "account_logout",
            "newsletter_confirm", "newsletter_unsubscribe",
            "notifications_page", "admin_deal_reports",
        )
        or (request.endpoint == "deals" and reg != "us")
    )
    return {"region": reg, "currency_symbol": sym,
            "cats": CATS,
            "is_local": is_local,
            "show_refresh": os.environ.get("ENABLE_REFRESH") == "1",
            "retailers": RETAILERS.get(reg, RETAILERS["us"]),
            "available_regions": available_regions,
            "region_codes": list(REGION_CURRENCY),
            "region_has_data": region_available,
            "region_prefix": _region_path(reg),
            "region_canonical": _region_url(),
            "site_origin": _page_origin(),
            "hreflang_links": _hreflang_links(available_regions) if not noindex else [],
            "region_noindex": noindex,
            "data_saved_ts": saved_ts,
            "data_age_days": age_days,
            "prices_are_recent": age_days is not None and age_days <= 14,
            "alerts_enabled": alert_store.enabled(),
            "has_account_cookie": bool(
                has_request_context()
                and request.cookies.get(account_store.SESSION_COOKIE)
            ),
            "csp_nonce": getattr(g, "csp_nonce", ""),
            "adsense_client": os.environ.get("ADSENSE_CLIENT") or "ca-pub-2012616805883507"}

CATS = {
    "cpu": {"key": "cpus", "title": "CPUs", "value_col": "value", "value_label": "CPU Value (Mark/$)"},
    "gpu": {"key": "gpus", "title": "GPUs", "value_col": "value", "value_label": "GPU Value (Score/$)"},
    "memory": {"key": "memory", "title": "Memory (RAM)", "value_col": "value", "value_label": "Value (1/$ per GB)"},
    "storage": {"key": "storage", "title": "Storage (SSD/HDD)", "value_col": "value", "value_label": "Value (1/$ per GB)"},
    "psu": {"key": "psu", "title": "Power Supplies", "value_col": "value", "value_label": "Value (W/$)"},
    "motherboard": {"key": "motherboard", "title": "Motherboards", "value_col": "value", "value_label": "Value (1/$)"},
    "case": {"key": "case", "title": "Cases", "value_col": "value", "value_label": "Value (1/$)"},
    "cooler": {"key": "cooler", "title": "CPU Coolers", "value_col": "value", "value_label": "Value (1/$)"},
    "prebuilt": {"key": "prebuilts", "title": "Prebuilts", "value_col": "value", "value_label": "Value (1/$)"},
    "monitor": {"key": "monitor", "title": "Monitors", "value_col": "value", "value_label": "Value (1/$)"},
    "keyboard": {"key": "keyboard", "title": "Keyboards", "value_col": "value", "value_label": "Value (1/$)"},
    "mouse": {"key": "mouse", "title": "Mice", "value_col": "value", "value_label": "Value (1/$)"},
    "headphones": {"key": "headphones", "title": "Headphones", "value_col": "value", "value_label": "Value (1/$)"},
    "network": {"key": "network", "title": "Network Adapters", "value_col": "value", "value_label": "Value (1/$)"},
    "ups": {"key": "ups", "title": "UPS / Battery Backups", "value_col": "value", "value_label": "Value (VA/$)"},
    "sound": {"key": "sound", "title": "Sound Cards", "value_col": "value", "value_label": "Value (1/$)"},
    "webcam": {"key": "webcam", "title": "Webcams", "value_col": "value", "value_label": "Value (1/$)"},
    "speakers": {"key": "speakers", "title": "Computer Speakers", "value_col": "value", "value_label": "Value (1/$)"},
    "external_storage": {"key": "external_storage", "title": "External Storage", "value_col": "value", "value_label": "Value (1/$ per GB)"},
    "router": {"key": "router", "title": "Routers", "value_col": "value", "value_label": "Value (1/$)"},
    "thermal_paste": {"key": "thermal_paste", "title": "Thermal Paste", "value_col": "value", "value_label": "Value (1/$)"},
    "surge_protector": {"key": "surge_protector", "title": "Surge Protectors", "value_col": "value", "value_label": "Value (1/$)"},
}

_PART_SLUG_CACHE = {}
_REGION_CACHE_LIMIT = max(16, len(SUPPORTED_REGIONS) * 2)


def _lru_cache_put(cache, key, value, limit=None):
    limit = limit or _REGION_CACHE_LIMIT
    cache.pop(key, None)
    cache[key] = value
    while len(cache) > limit:
        cache.pop(next(iter(cache)), None)


def _part_slug_sets(region):
    version = cache_metadata(region).get("saved_at")
    if version is not None:
        cached = _PART_SLUG_CACHE.get((region, version))
        if cached is not None:
            return cached
    data = get_data(region=region) or {}
    key = (region, data.get("_saved_at") or version or id(data))
    cached = _PART_SLUG_CACHE.get(key)
    if cached is not None:
        _lru_cache_put(_PART_SLUG_CACHE, key, cached)
        return cached
    sets = {}
    for cat, meta in CATS.items():
        slugs = set()
        for row in data.get(meta["key"], []) or []:
            if isinstance(row, dict) and row.get("name"):
                slugs.add(part_slug(row["name"]))
        sets[cat] = slugs
    _lru_cache_put(_PART_SLUG_CACHE, key, sets)
    return sets


def _part_hreflang(cat, slug):
    """Only advertise regional variants that are indexable in that region."""
    links = []
    regions = _available_regions()
    for region in regions:
        if slug in _part_indexable_sets(region).get(cat, set()):
            links.append({
                "lang": REGION_HREFLANG[region],
                "url": _region_url(region=region),
            })
    if ("us" in regions
            and slug in _part_indexable_sets("us").get(cat, set())):
        links.append({"lang": "x-default", "url": _region_url(region="us")})
    return links


# Leaderboards are recommendations, so they use the same current-part floors as
# the front page. Category tables still show the complete dataset.
LEADERBOARD_EXTRAS = {
    "storage": is_current_storage,
    "psu": is_current_psu,
    "memory": is_consumer_memory,
}


def _model_key(cat, row):
    if cat == "cpu":
        return cpu_model_key(row.get("name"))
    if cat == "gpu":
        vram = row.get("vram_gb")
        if vram is None:
            m = _re.search(r"(\d+)\s*GB", row.get("name") or "", _re.I)
            vram = int(m.group(1)) if m else None
        return (gpu_model_key(row.get("name")), vram)
    return None


def _dedupe_models(cat, rows):
    """Keep the best benchmark row per physical model/VRAM variant."""
    if cat not in ("cpu", "gpu"):
        return rows
    metric = "mark" if cat == "cpu" else "score"
    best = {}
    for row in rows:
        key = _model_key(cat, row)
        if not key:
            continue
        if key not in best or (row.get(metric) or 0) > (best[key].get(metric) or 0):
            best[key] = row
    return list(best.values())

REGION_HREFLANG = {
    "us": "en-US", "uk": "en-GB", "ca": "en-CA", "au": "en-AU",
    "de": "en-DE", "fr": "en-FR", "es": "en-ES", "it": "en-IT",
    "in": "en-IN", "nz": "en-NZ", "ie": "en-IE", "be": "en-BE",
    "se": "en-SE",
}


class _RegionPrefixMiddleware:
    """Serve every page under /uk, /ca, /au, /de, ... without duplicating routes."""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO") or "/"
        first, _, rest = path.lstrip("/").partition("/")
        prefix = ""
        if first in REGION_CURRENCY:
            prefix = "/" + first
            environ["app.region"] = first
            environ["PATH_INFO"] = "/" + rest if rest else "/"
        environ["app.region_prefix"] = prefix
        return self.wsgi_app(environ, start_response)


app.wsgi_app = _RegionPrefixMiddleware(app.wsgi_app)


def _region():
    if not has_request_context():
        return "us"
    forced = request.environ.get("app.region")
    if forced in REGION_CURRENCY:
        return forced
    for candidate in (
        request.args.get("region"),
        request.cookies.get("region"),
    ):
        if candidate in REGION_CURRENCY:
            return candidate
    return "us"


def _region_path(region):
    return "" if region == "us" else "/" + region


def _regional_location(path):
    """Keep server redirects inside the active regional URL space."""
    if not path or not path.startswith("/") or path.startswith("//"):
        return path
    region = _region()
    prefix = _region_path(region)
    if not prefix or path == prefix or path.startswith(prefix + "/"):
        return path
    return prefix + path


def _site_origin():
    """Return the configured public origin, independent of the request host."""
    return (os.environ.get("SITE_URL") or alert_store.BASE_URL or "").rstrip("/")


def _page_origin():
    """Prefer the configured canonical origin over a proxy-supplied scheme."""
    try:
        host = (urlsplit("//" + (request.host or "")).hostname or "").lower()
    except ValueError:
        host = ""
    origin = _site_origin()
    if origin:
        origin_host = (urlsplit(origin).hostname or "").lower()
        if host and (
            host == origin_host
            or host == "www." + origin_host
            or host.endswith(".onrender.com")
        ):
            return origin
    return request.host_url.rstrip("/")


def _is_cross_site_browser_request():
    """True for state-changing requests with a foreign Origin/Referer.

    Requests without either header (native clients, tests, curl) are allowed;
    browsers send Origin/Referer on cross-site form/JS POSTs.
    """
    source = request.headers.get("Origin") or request.headers.get("Referer") or ""
    if not source:
        return False
    try:
        origin_host = (urlsplit(source).hostname or "").lower().rstrip(".")
    except ValueError:
        return True
    if not origin_host:
        return True
    request_host = (
        urlsplit("//" + (request.host or "")).hostname or ""
    ).lower().rstrip(".")
    hosts = set()
    if request_host:
        hosts.add(request_host)
        hosts.add(request_host[4:] if request_host.startswith("www.") else "www." + request_host)
    configured = _site_origin()
    if configured:
        site_host = (urlsplit(configured).hostname or "").lower().rstrip(".")
        if site_host:
            hosts.add(site_host)
            hosts.add(site_host[4:] if site_host.startswith("www.") else "www." + site_host)
    return origin_host not in hosts


def _request_is_https():
    if request.is_secure:
        return True
    if (request.headers.get("X-Forwarded-Proto") or "").lower() == "https":
        return True
    return _page_origin().startswith("https://")


def _region_url(path=None, region=None, external=True):
    """Absolute URL for the current page in a given region."""
    path = request.path if path is None else path
    region = _region() if region is None else region
    base = _page_origin() if external else ""
    return f"{base}{_region_path(region)}{path}"


_NOINDEX_ENDPOINTS = frozenset({
    "search", "watchlist", "savedbuilds", "account_page",
    "account_login", "account_verify", "account_logout",
    "newsletter_confirm", "newsletter_unsubscribe",
    "notifications_page", "admin_deal_reports",
})


def _hreflang_links(available_regions=None, path=None, query=None):
    if not has_request_context():
        return []
    if request.path.startswith(("/api/", "/static/", "/sitemap", "/export/", "/alerts/")):
        return []
    if request.endpoint in _NOINDEX_ENDPOINTS:
        return []
    regions = available_regions or ["us"]
    path = request.path if path is None else path
    if query is None:
        query = request.query_string.decode("utf-8", "replace") if request.query_string else ""
    suffix = ("?" + query) if query else ""

    def alternate(region):
        return _region_url(path=path, region=region) + suffix

    links = []
    for region in SUPPORTED_REGIONS:
        if region not in regions:
            continue
        if request.endpoint == "deals" and region != "us":
            # Regional deals pages are intentionally noindex; do not advertise
            # them as hreflang alternates from the indexable US page.
            continue
        links.append({
            "lang": REGION_HREFLANG[region],
            "url": alternate(region),
        })
    if "us" in regions and links:
        links.append({"lang": "x-default", "url": alternate("us")})
    return links

def _safe_http_url(value):
    """Lightweight scheme/host check for links we render but never fetch."""
    raw = str(value or "").strip()
    if not raw or any(ch in raw for ch in "\\\x00\r\n\t "):
        return ""
    try:
        parts = urlsplit(raw)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return ""
        if parts.username or parts.password:
            return ""
        parts.port
    except ValueError:
        return ""
    return raw


_GO_SECRET = (os.environ.get("GO_LINK_SECRET") or secrets.token_hex(32)).encode("utf-8")
_GO_SECRET_PREVIOUS = (
    os.environ.get("GO_LINK_SECRET_PREVIOUS") or ""
).strip().encode("utf-8")
AMAZON_HOST_RE = _re.compile(
    r"(^|\.)amazon\.(?:com|co\.uk|ca|com\.au|de|fr|es|it|in|ie|com\.be|"
    r"se|nl|com\.br|com\.mx|co\.jp|com\.tr|ae|sg|pl)$",
    _re.I,
)


def _go_signature(url, secret=None):
    key = _GO_SECRET if secret is None else secret
    return hmac.new(key, str(url).encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def _go_signature_valid(url, signature):
    if not signature:
        return False
    if _token_equal(signature, _go_signature(url)):
        return True
    if _GO_SECRET_PREVIOUS:
        return _token_equal(
            signature, _go_signature(url, _GO_SECRET_PREVIOUS)
        )
    return False


def _signed_go_path(url, cat=None, price=None):
    """Return a tamper-proof first-party redirect path for an outbound URL."""
    params = {"u": url, "sig": _go_signature(url)}
    if cat in CATS:
        params["c"] = cat
    try:
        amount = float(price)
    except (TypeError, ValueError):
        amount = None
    if amount is not None and 0 < amount < 1_000_000:
        params["p"] = f"{amount:.2f}"
    return "/go?" + urlencode(params)


app.jinja_env.globals["outbound_url"] = _signed_go_path


def _affiliate_url(url):
    url = monetization.apply_affiliate_params(url)
    tag = (os.environ.get("AMAZON_ASSOCIATE_TAG") or "").strip()
    if not tag:
        return url
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not AMAZON_HOST_RE.search(host):
        return url
    query = [
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() != "tag"
    ]
    query.append(("tag", tag))
    return urlunsplit((
        parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment
    ))


def _rows(cat):
    cache = get_data(region=_region())
    if not cache:
        return []
    key = CATS[cat]["key"]
    rows = cache.get(key, [])
    if not isinstance(rows, list):
        return []
    # Cache files are scraped data. A single malformed entry must not take
    # down /api/data, /search or CSV export for the whole category.
    rows = [row for row in rows if isinstance(row, dict)]
    if cat == "prebuilt":
        clean = []
        for row in rows:
            link = (_safe_http_url(row.get("link"))
                    or _safe_http_url(row.get("source_url")))
            clean.append(dict(row, link=link, source_url=link))
        rows = clean
    return rows

@app.route("/")
def index():
    cache = get_data(region=_region())
    info = cache_info(cache)
    age_days = None
    if cache and cache.get("_saved_at"):
        age_days = max(0.0, (_time.time() - float(cache["_saved_at"])) / 86400)
    prices_are_recent = age_days is not None and age_days <= 14

    # Top value picks. These use the same eligibility rules as the category
    # pages, so server CPUs and old GPU generations cannot win the front page.
    def top(key, cat, n=6, extra=None):
        rows = cache.get(key, []) if cache else []
        rows = [r for r in rows if isinstance(r, dict) and is_eligible(cat, r) and r.get("value")]
        if extra:
            rows = [r for r in rows if extra(r)]
        # When Newegg price overrides are present, rank only parts with a
        # current retail price instead of a stale benchmark price.
        if cat in ("cpu", "gpu") and any(r.get("price_source") for r in rows):
            rows = [r for r in rows if r.get("price_source")]
        rows = _dedupe_models(cat, rows)
        rows.sort(key=lambda r: r.get("value") or 0, reverse=True)
        return rows[:n]

    top_cpu = top("cpus", "cpu") if prices_are_recent else []
    top_gpu = top("gpus", "gpu") if prices_are_recent else []
    top_stor = top("storage", "storage", extra=is_current_storage) if prices_are_recent else []
    top_psu = top("psu", "psu", extra=is_current_psu) if prices_are_recent else []

    # Newest deal
    try:
        newest_deal = (fetch_deals("newest") or [None])[0]
    except Exception as exc:
        logger.warning("could not load newest deal: %s", exc)
        newest_deal = None
    if newest_deal:
        newest_deal = dict(newest_deal)
        newest_deal["part"] = _match_deal_part(newest_deal, _deal_part_index("us"))

    # RAM/storage/PSU best by unit price, among current priced parts only.
    mem = [r for r in (cache.get("memory", []) if cache else [])
           if isinstance(r, dict) and is_eligible("memory", r)
           and is_consumer_memory(r) and r.get("price_per_gb")]
    mem.sort(key=lambda r: r["price_per_gb"])
    top_mem = mem[:6] if prices_are_recent else []

    # Compact category directory: cheapest eligible price rather than a raw
    # row count, which is more useful when deciding where to start.
    cat_stats = {}
    for key, meta in CATS.items():
        rows = [r for r in (cache.get(meta["key"], []) if cache else [])
                if isinstance(r, dict)]
        prices = [r.get("price") for r in rows if is_eligible(key, r) and r.get("price")]
        cat_stats[key] = {"title": meta["title"], "count": len(rows),
                          "from": min(prices) if (prices and prices_are_recent) else None}

    return render_template("index.html", info=info, top_cpu=top_cpu, top_gpu=top_gpu,
                           newest_deal=newest_deal,
                           top_mem=top_mem, top_stor=top_stor, top_psu=top_psu,
                           cat_stats=cat_stats, cats=CATS,
                           prices_are_recent=prices_are_recent, data_age_days=age_days)

@app.route("/category/<cat>")
def category(cat):
    if cat not in CATS:
        return redirect(_regional_location(url_for("index")))
    return render_template("category.html", cat=cat, meta=CATS[cat], cats=CATS)

def _sort_key(v):
    if v is None:
        return None
    if isinstance(v, dict):
        for k in ("default", "max", "min"):
            if isinstance(v.get(k), (int, float)):
                return (0, float(v[k]))
        return None
    if isinstance(v, (int, float)):
        return (0, float(v))
    return (1, str(v).lower())

# Keep each /api/data response comfortably below the ~250 KB payload bound
# for the widest categories (storage rows are ~600 bytes each). The category
# UI requests 100 rows per page; 350 leaves headroom for other clients.
MAX_DATA_LIMIT = 350


@app.route("/api/data/<cat>")
def api_data(cat):
    retry = _rate_limited("api_data", 240)
    if retry:
        return _rate_response(retry)
    if cat not in CATS:
        return jsonify({"error": "unknown category"}), 404
    rows = _rows(cat)
    if request.args.get("eligible") == "1":
        rows = [r for r in rows if is_eligible(cat, r)]
    q = (request.args.get("q") or "").strip().lower()
    if q:
        rows = [r for r in rows if q in (r.get("name") or "").lower() or q in (r.get("brand") or "").lower() or q in str(r.get("model") or "").lower()]
    name_values = request.args.getlist("names")
    if name_values:
        wanted_names = {
            str(value) for value in name_values if str(value).strip()
        }
        if wanted_names:
            wanted_names = set(list(wanted_names)[:200])
            rows = [r for r in rows if r.get("name") in wanted_names]
    # price range
    min_price = request.args.get("min_price")
    max_price = request.args.get("max_price")
    try:
        if min_price not in (None, ""):
            mn = float(min_price)
            rows = [r for r in rows if (r.get("price") is not None) and r.get("price") >= mn]
    except ValueError:
        pass
    try:
        if max_price not in (None, ""):
            mx = float(max_price)
            rows = [r for r in rows if (r.get("price") is not None) and r.get("price") <= mx]
    except ValueError:
        pass
    # cores range (cpu)
    min_cores = request.args.get("min_cores")
    max_cores = request.args.get("max_cores")
    try:
        if min_cores not in (None, ""):
            mn = int(min_cores)
            rows = [r for r in rows if (r.get("cores") is not None) and r.get("cores") >= mn]
    except ValueError:
        pass
    try:
        if max_cores not in (None, ""):
            mx = int(max_cores)
            rows = [r for r in rows if (r.get("cores") is not None) and r.get("cores") <= mx]
    except ValueError:
        pass
    # vram/length range (gpu)
    min_vram = request.args.get("min_vram")
    max_vram = request.args.get("max_vram")
    try:
        if min_vram not in (None, ""):
            mn = float(min_vram)
            rows = [r for r in rows if (r.get("vram_gb") is not None) and r.get("vram_gb") >= mn]
    except ValueError:
        pass
    try:
        if max_vram not in (None, ""):
            mx = float(max_vram)
            rows = [r for r in rows if (r.get("vram_gb") is not None) and r.get("vram_gb") <= mx]
    except ValueError:
        pass
    min_length = request.args.get("min_length")
    max_length = request.args.get("max_length")
    try:
        if min_length not in (None, ""):
            mn = float(min_length)
            rows = [r for r in rows if (r.get("length") is not None) and r.get("length") >= mn]
    except ValueError:
        pass
    try:
        if max_length not in (None, ""):
            mx = float(max_length)
            rows = [r for r in rows if (r.get("length") is not None) and r.get("length") <= mx]
    except ValueError:
        pass
    # filters
    for f in request.args:
        if f.startswith("filter_"):
            col = f[len("filter_"):]
            val = request.args.get(f)
            if val:
                rows = [r for r in rows if str(r.get(col)).lower() == str(val).lower()]
    sort = request.args.get("sort", "value")
    order = request.args.get("order", "desc")
    reverse = order == "desc"
    keyed = [(r, _sort_key(r.get(sort))) for r in rows]
    non_null = [(r, k) for r, k in keyed if k is not None]
    nulls = [r for r, k in keyed if k is None]
    non_null.sort(key=lambda t: t[1], reverse=reverse)
    rows_sorted = [r for r, _ in non_null] + nulls

    try:
        offset = max(0, int(request.args.get("offset", 0)))
        limit = max(1, min(MAX_DATA_LIMIT, int(request.args.get("limit", 200))))
    except ValueError:
        offset, limit = 0, 200
    page = []
    region = _region()
    for row in rows_sorted[offset:offset+limit]:
        if isinstance(row, dict):
            exact = _exact_retailer_url(row, region)
            page.append(dict(row,
                             buy_url=_signed_go_path(exact, cat, row.get("price")) if exact else None,
                             buy_label=_retailer_label(row) if exact else "",
                             slug=part_slug(row.get("name") or "")))
        else:
            page.append(row)
    return jsonify({"total": len(rows_sorted), "rows": page, "cat": cat})

BUILD_PART_FIELDS = {
    "cpu": ("name", "price", "socket", "tdp", "mark"),
    "gpu": ("name", "price", "score", "length"),
    "memory": ("name", "price", "module_type", "capacity_gb"),
    "storage": ("name", "price", "storage_type", "capacity_gb"),
    "psu": ("name", "price", "wattage"),
    "motherboard": ("name", "price", "socket", "max_ram_gb", "form_factor"),
    "case": ("name", "price", "form_factor"),
    "cooler": ("name", "price", "radiator_size"),
}


@app.route("/api/build-parts/<cat>")
def api_build_parts(cat):
    """Compact part list for the build calculator (no table-only columns)."""
    retry = _rate_limited("api_build_parts", 240)
    if retry:
        return _rate_response(retry)
    if cat not in CATS:
        return jsonify({"error": "unknown"}), 404
    fields = BUILD_PART_FIELDS.get(cat, ("name", "price"))
    rows = [
        row for row in _rows(cat)
        if isinstance(row, dict) and row.get("name") and is_eligible(cat, row)
    ]
    rows.sort(key=lambda row: row.get("value") or 0, reverse=True)
    payload = [
        {key: row.get(key) for key in fields if row.get(key) is not None}
        for row in rows[:2000]
    ]
    return jsonify({"cat": cat, "rows": payload})


@app.route("/api/compare-parts/<cat>")
def api_compare_parts(cat):
    """Return only the up-to-six rows selected on the compare page."""
    retry = _rate_limited("api_compare_parts", 60)
    if retry:
        return _rate_response(retry)
    if cat not in CATS:
        return jsonify({"error": "unknown"}), 404
    names = [name for name in request.args.getlist("name") if name][:6]
    if not names:
        return jsonify({"cat": cat, "rows": []})
    wanted = set(names)
    rows = {
        row.get("name"): row for row in _rows(cat)
        if isinstance(row, dict) and row.get("name") in wanted
    }
    return jsonify({
        "cat": cat,
        "rows": [
            dict(rows[name], slug=part_slug(name))
            for name in names if name in rows
        ],
    })


def _insights_authorised():
    expected = (
        os.environ.get("RUM_TOKEN")
        or os.environ.get("CSP_REPORT_TOKEN")
        or os.environ.get("DEAL_LINK_TOKEN")
    )
    if not expected:
        return False
    token = request.headers.get("X-Insights-Token") or ""
    return _token_equal(token, expected)


@app.route("/go")
def go():
    """First-party outbound redirect with click counting and optional affiliate tag."""
    retry = _rate_limited("go", 240)
    if retry:
        return _rate_response(retry)
    target = _safe_http_url(request.args.get("u") or "")
    signature = request.args.get("sig") or ""
    if not target or not _go_signature_valid(target, signature):
        abort(400)
    target = _affiliate_url(target)
    analytics.track_async("outbound", urlsplit(target).hostname or "unknown")
    cat = request.args.get("c") or ""
    if cat in CATS:
        analytics.track_async("outbound_category", cat)
    return redirect(target, code=302)


@app.route("/api/insights")
def api_insights():
    if not _insights_authorised():
        return jsonify({"error": "forbidden"}), 403
    return jsonify(analytics.summary(request.args.get("days", 7)))


@app.route("/api/insights/revenue")
def api_insights_revenue():
    if not _insights_authorised():
        return jsonify({"error": "forbidden"}), 403
    days = request.args.get("days", 7)
    summary = analytics.summary(days)
    return jsonify(monetization.revenue_summary(summary.get("events"), summary.get("days")))


@app.route("/api/meta/<cat>")
def api_meta(cat):
    retry = _rate_limited("api_meta", 120)
    if retry:
        return _rate_response(retry)
    if cat not in CATS:
        return jsonify({"error": "unknown"}), 404
    rows = _rows(cat)
    # distinct values for some fields
    meta = {}
    for col in ("brand", "storage_type", "efficiency", "module_type", "form_factor", "socket", "panel_type"):
        from collections import Counter
        c = Counter(str(r.get(col)) for r in rows if r.get(col) not in (None, ""))
        # keep values that appear at least 5 times, sorted by frequency then name
        vals = [v for v, n in c.most_common() if n >= 5]
        vals = sorted(set(vals))
        if vals:
            meta[col] = vals
    return jsonify(meta)

def _authorized(request):
    """Fail closed: always require the configured scrape token."""
    expected = os.environ.get("SCRAPE_TOKEN")
    if not expected:
        return False
    token = request.headers.get("X-Scrape-Token") or request.form.get("token")
    return _token_equal(token, expected)

@app.route("/api/scrape", methods=["POST"])
def api_scrape():
    if not _authorized(request):
        return "forbidden", 403
    get_data(force=True, region=_region())
    return jsonify({"started": True})

@app.route("/refresh", methods=["POST"])
def refresh():
    if not _authorized(request):
        return "forbidden", 403
    get_data(force=True, region=_region())
    referrer = request.referrer or ""
    target = (referrer if referrer.startswith(request.host_url)
              else _regional_location(url_for("index")))
    return redirect(target)

@app.route("/install")
def install():
    return render_template("install.html", cats=CATS)

def _source_health(sources, now=None):
    """Add freshness and overall health flags to source records."""
    now = _time.time() if now is None else now
    result = {}
    for name, record in (sources or {}).items():
        if not isinstance(record, dict):
            continue
        last_success = _as_datetime(record.get("last_success"))
        age_hours = None
        if last_success:
            age_hours = max(0.0, (now - last_success.timestamp()) / 3600)
        healthy = bool(last_success and age_hours is not None
                       and age_hours <= 24 and not record.get("error"))
        stale = bool(last_success and age_hours is not None and age_hours > 24)
        result[name] = {
            **record,
            "age_hours": round(age_hours, 1) if age_hours is not None else None,
            "healthy": healthy,
            "stale": stale,
        }
    return result


@app.route("/sources")
def sources():
    info = cache_info(get_data(region=_region()))
    _ensure_deals_loaded()
    return render_template("sources.html", info=info, cats=CATS,
                           deal_sources=_source_health(_deals_cache.get("sources")),
                           deals_updated=_deals_cache.get("at"))


@app.route("/status")
def status_page():
    """Public reliability summary: part data, deal snapshot and source health."""
    _ensure_deals_loaded()
    us_cache = get_data(region="us") or {}
    saved_at = us_cache.get("_saved_at")
    cache_age = None
    if saved_at:
        try:
            cache_age = max(0.0, (_time.time() - float(saved_at)) / 3600)
        except (TypeError, ValueError):
            pass
    deals_at = _deals_cache.get("at")
    deal_age = None
    if deals_at:
        try:
            deal_age = max(0.0, (_time.time() - float(deals_at)) / 3600)
        except (TypeError, ValueError):
            pass
    sources = _source_health(_deals_cache.get("sources"))
    healthy_sources = sum(1 for item in sources.values() if item.get("healthy"))
    total_sources = len(sources)
    deals_count = len(_deals_cache.get("data") or [])
    cache_ok = bool(us_cache) and cache_age is not None and cache_age <= HEALTH_CACHE_MAX_AGE_HOURS
    deals_ok = deals_count > 0 and (deal_age is None or deal_age <= 24)
    okay = cache_ok and deals_ok and (not total_sources or healthy_sources > 0)
    status = {
        "ok": okay,
        "label": "Healthy" if okay else "Degraded",
        "cache_ok": cache_ok,
        "deals_ok": deals_ok,
        "cache_age_hours": round(cache_age, 1) if cache_age is not None else None,
        "deal_age_hours": round(deal_age, 1) if deal_age is not None else None,
        "deals_count": deals_count,
        "healthy_sources": healthy_sources,
        "total_sources": total_sources,
        "alerts_configured": alert_store.enabled(),
    }
    return render_template("status.html", cats=CATS, status=status,
                           sources=sources, deals_updated=deals_at,
                           cache_saved_at=saved_at)

def _csv_safe(value):
    """Neutralise spreadsheet formula prefixes in exported cells."""
    if isinstance(value, str) and value.lstrip()[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


@app.route("/export/<cat>.csv")
def export_csv(cat):
    retry = _rate_limited("export_csv", 30)
    if retry:
        return _rate_response(retry)
    if cat not in CATS:
        return "not found", 404
    rows = _rows(cat)
    if not rows:
        return "no data", 404
    fieldnames = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        for key in row:
            if key not in seen:
                seen.add(key)
                fieldnames.append(key)
    buf = io.StringIO()
    safe_headers = {key: _csv_safe(key) for key in fieldnames}
    writer = csv.DictWriter(
        buf, fieldnames=[safe_headers[key] for key in fieldnames],
        extrasaction="ignore",
    )
    writer.writeheader()
    for r in rows:
        writer.writerow({
            safe_headers[key]: _csv_safe(r.get(key)) for key in fieldnames
        })
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={cat}.csv"})

PC_PART_KEYWORDS = ["ryzen", "core i3", "core i5", "core i7", "core i9", "core ultra", "processor", "cpu", "graphics card", "gpu", "geforce", "radeon", "rtx", "gtx", "rx 6", "rx 7", "rx 9", "motherboard", "ddr4", "ddr5", "ssd", "nvme", "hard drive", "hdd", "power supply", "psu", "cpu cooler", "aio cooler", "liquid cooler", "thermal paste", "pc case", "monitor", "keyboard", "mouse", "graphics tablet", "drawing tablet", "pen tablet", "headphones", "headset", "speaker", "webcam", "network adapter", "wifi", "bluetooth", "ups", "battery backup", "sound card", "external storage", "external drive", "ram", "memory", "router", "mesh wifi", "surge protector"]

_deals_cache = {
    "at": 0.0, "data": [], "loading": False, "sources": {},
    "loaded": False, "attempted_at": 0.0, "fail_count": 0,
}
_deals_lock = _threading.Lock()
_deals_load_event = None
DEAL_HEALTH_PATH = os.path.join(os.path.dirname(__file__), "data", "deal_health.json")
DEAL_HEALTH_RETRY_SECONDS = 60
_deal_health = {
    "loaded": False,
    "entries": {},
    "summary": {},
    "checked_at": None,
    "running": False,
    "attempted_at": 0.0,
    "last_error": None,
}
_deal_health_lock = _threading.Lock()
MAX_PLAUSIBLE_DISCOUNT = 92.0
MAX_WAS_PRICE_MULTIPLE = 6.0
MAX_SNAPSHOT_PRICE_JUMP = 3.0


def _healthy_prices(price, was_price):
    """Drop original prices that cannot be real discounts."""
    price = _finite_float(price)
    if price is not None and price <= 0:
        price = None
    was_price = _finite_float(was_price)
    if was_price is not None:
        if price is None or was_price <= price:
            was_price = None
        elif was_price > price * MAX_WAS_PRICE_MULTIPLE:
            was_price = None
        elif (was_price - price) / was_price * 100 > MAX_PLAUSIBLE_DISCOUNT:
            was_price = None
    return price, was_price, _deal_discount({"price": price, "was_price": was_price})


def _deal_health_ts(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _ensure_deal_health_loaded():
    if _deal_health.get("loaded"):
        return
    now = _time.time()
    if now - _deal_health_ts(_deal_health.get("attempted_at")) < DEAL_HEALTH_RETRY_SECONDS:
        return
    with _deal_health_lock:
        if _deal_health.get("loaded"):
            return
        now = _time.time()
        if now - _deal_health_ts(_deal_health.get("attempted_at")) < DEAL_HEALTH_RETRY_SECONDS:
            return
        _deal_health["attempted_at"] = now
        entries = deal_health.load(DEAL_HEALTH_PATH)
        if entries is None:
            _deal_health["last_error"] = "unreadable"
            logger.warning("deal health store is unreadable; will retry")
            return
        _deal_health["entries"] = entries
        _deal_health["checked_at"] = max(
            (_deal_health_ts(item.get("checked_at"))
             for item in entries.values() if isinstance(item, dict)),
            default=0,
        ) or None
        _deal_health["last_error"] = None
        _deal_health["loaded"] = True


def _deal_health_entry(deal):
    _ensure_deal_health_loaded()
    key = deal_health.link_key(deal.get("link") or "")
    entries = _deal_health.get("entries")
    entry = entries.get(key) if isinstance(entries, dict) else None
    return entry if isinstance(entry, dict) else {}


def _deal_is_dead(deal):
    entry = _deal_health_entry(deal)
    if entry.get("status") != "dead":
        return False
    # Re-check stale failures before hiding a deal forever.
    return (_time.time() - _deal_health_ts(entry.get("checked_at"))) < 30 * 86400


def _annotate_deal_health(deal):
    entry = _deal_health_entry(deal)
    deal.pop("link_dead", None)
    if entry:
        last_ok = _deal_health_ts(entry.get("last_ok"))
        if last_ok:
            try:
                deal["last_verified"] = datetime.fromtimestamp(
                    last_ok, tz=timezone.utc
                ).isoformat()
            except (OverflowError, OSError, ValueError):
                pass
        if entry.get("status") == "dead":
            deal["link_dead"] = True
    return deal


def _run_deal_health_check():
    _ensure_deals_loaded()
    _ensure_deal_health_loaded()
    with _deal_health_lock:
        if _deal_health.get("running"):
            return
        if _deal_health.get("last_error") == "unreadable":
            logger.warning("deal link check skipped: persisted state unreadable")
            return
        _deal_health["running"] = True
        previous_entries = copy.deepcopy(_deal_health.get("entries") or {})
    try:
        entries, summary = deal_health.check_deals(
            list(_deals_cache.get("data") or []),
            previous=previous_entries,
            limit=40,
            workers=6,
            timeout=8,
        )
        # Preserve previously checked links even if a caller/stub returned
        # only the newly sampled subset.
        merged_entries = dict(previous_entries)
        merged_entries.update(entries or {})
        entries = merged_entries
        deal_health.save(DEAL_HEALTH_PATH, entries)
        with _deal_health_lock:
            _deal_health["entries"] = entries
            _deal_health["summary"] = summary
            _deal_health["checked_at"] = summary.get("checked_at")
            _deal_health["loaded"] = True
            _deal_health["last_error"] = None
            _deal_health["attempted_at"] = _time.time()
    except Exception as exc:
        logger.warning("deal link check failed: %s", exc)
    finally:
        with _deal_health_lock:
            _deal_health["running"] = False


def _deal_link_authorised():
    expected = os.environ.get("DEAL_LINK_TOKEN") or os.environ.get("ALERT_CRON_TOKEN")
    if not expected:
        return False
    token = request.headers.get("X-Deal-Link-Token") or ""
    return _token_equal(token, expected)
SYSTEM_KEYWORDS = ["lifepo4", "solar panel", "solar generator", "power station", "inverter", "car battery", "marine battery", "12v battery", "trolling motor", "gaming a16", "gaming a18", "rog zephyrus", "rog flow", "tuf gaming a1", "tuf gaming f1", "apple m4", "apple m5", "unified memory", "handheld", "anbernic", "emulator", "retro handheld", "game console", "raspberry pi", "office chair", "gaming chair", "desk", "baby", "infant", "toddler", "nursery", "stroller", "potty", "pull-up", "pull-ups", "pull ups", "training pants", "diaper", "diapers", "wipes", "pampers", "huggies", "easy ups", "toothbrush", "flosser", "hair dryer", "flat iron", "curling iron", "shaver", "epilator", "handbag", "backpack", "luggage", "duvet", "comforter", "pillowcase", "slipper", "slippers", "laptop", "notebook", "chromebook", "macbook", "mac mini", "mac pro", "imac", "prebuilt", "gaming pc", "desktop computer", "desktop pc", "desktop w/", "desktop:", "all-in-one", "thinkpad", "omnibook", "aspire", "yoga", "swift", "predator", "helios", "aegis", "loq", "alienware", "omen", "victus", "legion", "ideapad", "thinkcentre", "optiplex", "vostro", "latitude", "precision", "surface", "lego", "soup", "chowder", "clam", "grocery", "pantry", "drill", "mattress", "smartwatch", "filament", "picture frame", "phone", "mini pc", "car refrigerator", "portable fridge", "refrigerator", "beverage", "scanner", "soft-sided", "soft cooler", "hard cooler", "can cooler", "ozark", "trail", "insulated", "removable hard liner", "marine cooler", "3d", "printer", "marine cooler", "soft cooler", "hard cooler", "cooler cup", "mini fridge", "wine cooler", "insulated", "liquid death", "coleman", "stanley", "aurora", "dog", "cat", "pet", "puppy", "kitten", "feeder", "food", "dispenser", "bowl", "fish", "bird", "animal", "poultry", "livestock", "hamster", "rabbit", "reptile", "aquarium", "terrarium", "cage", "kennel", "litter", "groom", "leash", "collar", "treat", "molly", "cody", "disney", "minnie", "mickey", "earring", "earrings", "jewelry", "jewellery", "rhinestone", "necklace", "bracelet", "pendant", "brooch", "hoop earring", "mousetrap", "mouse trap", "rodent", "pest", "toy", "plush", "doll", "collectible", "costume", "cosplay", "apparel", "clothing", "shirt", "hoodie", "beanie", "headwear", "wearable", "sneakers", "boots", "sandals", "perfume", "makeup", "cosmetic", "skincare", "grill", "smoker", "pellet", "charcoal", "bbq", "barbecue", "pit boss", "air fryer", "pressure cooker", "slow cooker", "coffee maker", "espresso", "blender", "toaster", "microwave", "oven", "stove", "dishwasher", "vacuum", "lawn mower", "trimmer", "leaf blower", "generator", "patio", "furniture", "sofa", "mattress", "pillow", "blanket", "curtain", "rug", "lamp", "light bulb", "ceiling fan", "heater", "air conditioner", "humidifier", "dehumidifier", "appliance", "floor-standing", "floorstanding", "floor standing", "home theater", "home cinema", "home audio", "hi-fi", "hifi", "soundbar", "av receiver", "tower speaker", "portable speaker", "waterproof speaker", "outdoor speaker", "bluetooth speaker", "carabiner", "security camera", "surveillance", "cctv", "ip camera", "doorbell", "dashcam", "dash cam", "dash camera", "trail camera", "action camera", "nvr", "poe camera", "security cam", "reolink", "docking station", "displaylink", "usb-c dock", "usb dock", "usb docking", "usb hub", "thunderbolt dock", "projector", "carplay", "android auto", "car adapter", "blood glucose", "glucose", "co2", "air quality", "humidity", "blood pressure", "heart rate", "oximeter", "thermometer", "woodworking", "ryobi", "cordless router", "trim router", "plunge router", "compact router", "wallet", "rfid", "credit card", "card holder"]

POWER_TOOL_ROUTER_RE = _re.compile(
    r"\b(?:milwaukee|dewalt|de\s*walt|makita|ryobi|bosch|ridgid|"
    r"porter[- ]cable|metabo|hilti|festool|kobalt|craftsman|skil|worx|"
    r"m18|m12|cordless|brushless|18v|20v|12v|router\s+"
    r"(?:bits?|jigs?|templates?)|router\s+table|"
    r"plunge\s+router|trim\s+router|wood\s*router|"
    r"dove\s*tail(?:ing)?\s+jig|mortise\s+and\s+tenon|woodworking)\b",
    _re.I,
)


def _is_power_tool_router(title):
    """True for a woodworking/power-tool router, not a network router."""
    if not _re.search(r"\brouter\b", title or "", _re.I):
        return False
    return bool(POWER_TOOL_ROUTER_RE.search(title or ""))


COMPLETE_SYSTEM_RE = _re.compile(
    r"\b(?:gaming\s+desktop|gaming\s+pc|pre-?built|desktop\s+pc|desktop\s+computer|"
    r"cyberpower\s*pc|ideacentre|msi\s+crosshair|omnibook|vivobook|"
    r"all-in-one|lg\s+gram|geekbook|thinkpad|ideapad|macbook|chromebook|"
    r"galaxy\s+book\d*|msi\s+(?:titan|raider|stealth)|"
    r"mini\s+workstation|workstation\s+(?:pc|desktop)|"
    r"asus\s+(?:zephyrus|flow|rog\s+strix\s+scar|tuf\s+gaming\s+[af]\d))\b",
    _re.I,
)
LAPTOP_SIZE_RE = _re.compile(r"\b(?:1[3-8])\s*[\"″]", _re.I)
LAPTOP_SIGNAL_RE = _re.compile(
    r"\b(?:battery|lpddr\d|win(?:dows)?\s*11|ryzen\s+ai|core\s+ultra\s+\d+\s*h|"
    r"rtx\s+\d{4})\b",
    _re.I,
)


def _looks_like_generic_laptop(text):
    """A screen size plus at least two laptop-only signals.

    One signal alone (e.g. a portable monitor with a battery) is not enough.
    """
    if not LAPTOP_SIZE_RE.search(text or ""):
        return False
    signals = {m.group(0).lower() for m in LAPTOP_SIGNAL_RE.finditer(text or "")}
    return len(signals) >= 2


GAMING_DESKTOP_ACCESSORY_RE = _re.compile(
    r"\b(?:gaming\s+desktop|desktop\s+pc|desktop\s+computer|gaming\s+pc)\b"
    r"(?:\s+\w+){0,1}\s+"
    r"(?:speakers?|headset|headphones|keyboard|mouse|monitor|webcam|"
    r"microphone|mic|stand|mat|case|cooler|power\s+supply|psu|fan)\b",
    _re.I,
)
LAPTOP_SYSTEM_RE = _re.compile(r"\b(?:laptop|notebook)\b", _re.I)
LAPTOP_COMPONENT_RE = _re.compile(
    r"\b(?:laptop|notebook)\s+(?:ram|memory|ssd|hdd|hard\s+drive|drive|"
    r"charger|adapter|battery|power\s+supply|stand|cooler|cooling|fan|pad|"
    r"mat|sleeve|skin|case|bag|backpack|dock|docking\s+station|hub|screen|"
    r"display|keyboard|mouse|webcam|lock|replacement|parts?)\b",
    _re.I,
)


ACCESSORY_FOR_PC_RE = _re.compile(
    r"\bfor\s+(?:desktop|laptop|pc|computer|windows|mac)"
    r"(?:\s*[,/&]\s*(?:desktop|laptop|pc|computer))*\b",
    _re.I,
)
ACCESSORY_WORD_RE = _re.compile(
    r"\b(?:adapter|hub|dock|charger|stand|cooler|case|sleeve|bag|"
    r"keyboard|mouse|webcam|drive|enclosure|headset|headphones|speaker)\b",
    _re.I,
)
NETWORK_ADAPTER_RE = _re.compile(
    r"\b(?:wifi|wi-fi|wireless|network|ethernet|bluetooth)\b"
    r"[^|,]{0,45}\badapter\b",
    _re.I,
)


def _is_network_adapter(title):
    return bool(NETWORK_ADAPTER_RE.search(title or ""))


_CASE_COMPONENT_RE = _re.compile(
    r"(?:"
    r"\bgaming\s+pc\s+case\b|\bdesktop\s+(?:pc|computer)\s+case\b|"
    r"\b(?:pc|computer)\s+case\b|"
    r"\b(?:gaming\s+pc|desktop\s+pc)\b[^,|]{0,30}\b(?:case|chassis)\b|"
    r"\b(?:mid|full|mini)[- ]tower\b[^,|]{0,35}\b(?:case|chassis)\b|"
    r"\b(?:atx|matx|micro[- ]?atx|e[- ]?atx|itx|mini[- ]?itx)\b[^,|]{0,35}\bcase\b|"
    r"\bcase\b[^,|]{0,35}\b(?:tempered\s+glass|mid[- ]tower|full[- ]tower|atx|itx|airflow)\b"
    r")",
    _re.I,
)
_PSU_COMPONENT_RE = _re.compile(
    r"\b(?:power\s+supply|psu)\b", _re.I,
)
_PSU_SIGNAL_RE = _re.compile(
    r"\b\d{3,4}\s*w\b|80\s*\+|fully\s+modular|semi[- ]modular|atx\s+3",
    _re.I,
)


def _has_system_specs(title):
    text = title or ""
    cpu = _re.search(
        r"\b(?:ryzen|core\s*i[3579]|core\s*ultra|ultra\s*[3579]|"
        r"threadripper|athlon|celeron|pentium)\b",
        text, _re.I,
    )
    gpu = _re.search(
        r"\b(?:rtx|gtx|geforce|radeon|rx\s*\d{3,4}|arc\s*[ab]\d{3})\b",
        text, _re.I,
    )
    return bool(cpu and gpu)


def _component_category(title):
    """Detect a case/PSU/cooler heading that merely mentions 'gaming PC'."""
    text = title or ""
    if not text:
        return None
    has_specs = _has_system_specs(text)
    if has_specs:
        return None
    if _is_standalone_cooler(text):
        return "cooler"
    if _CASE_COMPONENT_RE.search(text):
        return "case"
    if (_PSU_COMPONENT_RE.search(text) and _PSU_SIGNAL_RE.search(text)
            and not _re.search(
                r"\b(?:ups|battery\s+backup|backup\s+battery|uninterruptible)\b",
                text, _re.I,
            )):
        return "psu"
    return None


def _is_complete_system(title):
    """True for a laptop or prebuilt, which is not a single PC component."""
    text = title or ""
    if _component_category(text):
        return False
    if GAMING_DESKTOP_ACCESSORY_RE.search(text) or LAPTOP_COMPONENT_RE.search(text):
        if not _has_system_specs(text):
            return False
    if ACCESSORY_FOR_PC_RE.search(text) and ACCESSORY_WORD_RE.search(text):
        if not _has_system_specs(text):
            return False
    if LAPTOP_SYSTEM_RE.search(text):
        return True
    return bool(COMPLETE_SYSTEM_RE.search(text) or _looks_like_generic_laptop(text))


HOME_AUDIO_RE = _re.compile(
    r"\b(?:sonos|echo\s+dot|marshall|jamo|wiim|sound\s*bar|"
    r"home\s+(?:theater|cinema|audio)|hi-?fi|av\s+receiver|"
    r"stereo\s+receiver|bookshelf\s+speakers?|floorstanding\s+speakers?|"
    r"tower\s+speakers?|bluetooth\s+home\s+speaker|smart\s+speaker|"
    r"streaming\s+amplifier|amplifiers?|mp3\s+player)\b",
    _re.I,
)
PC_AUDIO_CONTEXT_RE = _re.compile(r"\b(?:pc|computer|desktop|laptop|gaming)\b", _re.I)


def _is_home_audio(title):
    """Home-theater/consumer audio, not PC speakers.

    A title that explicitly says PC/computer/gaming is allowed through so
    real desktop speakers are not caught by a brand or "speaker" keyword.
    """
    text = title or ""
    if PC_AUDIO_CONTEXT_RE.search(text):
        return False
    return bool(HOME_AUDIO_RE.search(text))


KNOWN_NON_PC_DEAL_RE = _re.compile(
    r"\b(?:potty|pull[ -]?ups?|training\s+pants|diapers?|wipes|pampers|"
    r"huggies|easy\s+ups|baby|infant|toddler|nursery|stroller|"
    r"kids?|children'?s?|learning\s+toys?|toys?|plush|doll|leapfrog|"
    r"desks?|office\s+chairs?|gaming\s+chairs?|chairs?|furniture|sofa|couch|"
    r"mattress|bookcase|bookshelf|shelves|shelf|cabinet|nightstand|dresser)\b",
    _re.I,
)
# Multi-category retailer roundups are not a single PC part deal, even when
# one item in the title is a memory/storage product. Match the non-PC signals
# rather than the product keyword, so a specific Woot SSD deal still counts.
WOOT_TITLE_RE = _re.compile(
    r"\bwoot!?\b", _re.I
)
WOOT_DAILY_RE = _re.compile(r"\bdaily deals?\b", _re.I)
WOOT_HOME_FAVORITES_RE = _re.compile(r"\bhome favorites\b", _re.I)
WOOT_MORE_RE = _re.compile(r"(?:&(?:amp;)?|and)\s*more\b", _re.I)
WOOT_CATEGORY_RE = _re.compile(
    r"\b(?:home|tech|tools?|favorites|electronics|kitchen|outdoor|toys?|"
    r"garden|apparel|beauty|sports?)\b",
    _re.I,
)
# A capacity, memory generation, model number or price means the title is a
# specific product, not a category roundup.
SPECIFIC_PRODUCT_RE = _re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:GB|TB|MB)\b|"
    r"\b(?:DDR[45]|LPDDR[45])\b|"
    r"\b(?:RTX|GTX|RX)\s*\d{3,4}\b|"
    r"\b(?:core\s*i[3579]|ryzen\s*\d|ultra\s*\d)\b|"
    r"\b[A-Z]{1,4}[- ]?\d{3,5}[A-Z0-9-]*\b|"
    r"\$\s*\d",
    _re.I,
)


def _is_woot_roundup(title):
    """True for a multi-category Woot roundup, not a specific product.

    A title such as "Home Favorites: Corsair Vengeance 32GB DDR5" is a
    specific product even though it carries a Woot section label. A vague
    "Daily Deals: SanDisk Memory and More" is a roundup only when it lacks a
    capacity/model/price signal. A comma-separated set of category labels is
    checked before that specific-product exemption so an "Up to ..." price or
    capacity in a roundup headline does not defeat the filter.
    """
    text = title or ""
    if not WOOT_TITLE_RE.search(text):
        return False
    low = text.lower()
    parts = [part.strip() for part in low.split(",") if part.strip()]
    categories = sum(1 for part in parts if WOOT_CATEGORY_RE.search(part))
    is_daily = bool(WOOT_DAILY_RE.search(text))
    is_home = bool(WOOT_HOME_FAVORITES_RE.search(text))
    if (is_daily or is_home) and categories >= 2:
        return True
    if SPECIFIC_PRODUCT_RE.search(text):
        return False
    if is_daily:
        if WOOT_MORE_RE.search(text):
            return True
        if categories >= 2:
            return True
    if is_home and categories >= 2:
        return True
    return False
DEAL_ACCESSORY_RE = _re.compile(
    r"\b(?:memory\s*cards?|micro\s*sd(?:xc)?|sd\s*card|flash\s*card|cfexpress|"
    r"piano|midi\s+keyboard|cnc|mouse\s*pads?|keyboard\s+(?:accessor(?:y|ies)|wrist)|"
    r"monitor\s+(?:stand|mount|arm|riser)|desk\s+mount)\b",
    _re.I,
)
PAPER_PRODUCT_RE = _re.compile(
    r"\b(?:moleskine|planner|journal|notepad|sketchbook|softcover|hardcover)\b",
    _re.I,
)
SMART_HOME_RE = _re.compile(
    r"\b(?:smart\s+plugs?|smart\s+home|digital\s+calendar|"
    r"electronic\s+calendar|chore\s+chart|matter-compatible|"
    r"water\s+leak\s+(?:detectors?|sensors?)|leak\s+(?:detectors?|sensors?)|"
    r"smart\s+(?:water|leak|smoke|door|motion|temperature|humidity)"
    r"(?:\s+leak)?\s+(?:detectors?|sensors?|alarms?|monitors?))\b",
    _re.I,
)
CAR_TECH_RE = _re.compile(
    r"\b(?:carplay|android\s+auto|car\s+adapter|dash\s*cam|vehicle)\b",
    _re.I,
)
OUTDOOR_SPEAKER_RE = _re.compile(
    r"\b(?:indoor/outdoor\s+speakers?|outdoor\s+speakers?|patio\s+speakers?)\b",
    _re.I,
)
FUNKO_RE = _re.compile(
    r"\b(?:funko(?:\s*pop)?|pop!?\s*vinyl|vinyl\s+(?:figure|figurine)|"
    r"action\s+figure|collectible\s+figure)\b",
    _re.I,
)
APPLE_PRODUCT_RE = _re.compile(
    r"\b(?:apple|macbook(?:\s+(?:pro|air))?|mac\s+(?:mini|studio|pro)|imac|"
    r"ipad|iphone|airpods?|homepod|apple\s+watch)\b",
    _re.I,
)
# Workstation/server CPU families need sTRX/sWRX/SP or server boards and
# cannot participate in the consumer autobuilder.
WORKSTATION_CPU_RE = _re.compile(
    r"\b(?:threadripper(?:\s+pro)?|epyc|xeon|opteron)\b",
    _re.I,
)
STALE_DEAL_DAYS = 3
HIDE_STALE_DEAL_DAYS = 6
STALE_PART_PRICE_DAYS = 14
HISTORY_LOW_OUTLIER_RATIO = 0.35
HISTORY_HIGH_OUTLIER_RATIO = 3.0
DEAL_JUNK_RE = _re.compile(
    r"\b(?:power\s*bank|powerbank|portable\s+charger|"
    r"digital\s+signage|signage\s+(?:display|monitor)|digital\s+kiosk|"
    r"floor[- ]?standing\s+(?:kiosk|display|monitor)|lcd\s+totem|"
    r"totem\s+monitor|commercial\s+display|"
    r"makeup|cosmetic|eyeshadow|eye\s+shadow|lip\s+gloss|lipstick|"
    r"mascara|nail\s+polish|beauty\s+kit|skincare|perfume|fragrance|"
    r"docking\s+station|usb[- ]?c\s+(?:pro\s+)?dock|"
    r"thunderbolt\s+\d+\s+(?:dual\s+monitor\s+)?dock|"
    r"(?:dual|triple)\s+monitor\s+dock|"
    r"save\s+up\s+to\s+\d+%\s+on\s+select|"
    r"up\s+to\s+\d+%\s+off\s+select|"
    r"party\s+speakers?|cashback\s+sale|"
    r"studio\s+monitors?|center\s+channel\s+speakers?|"
    r"home\s+theater\s+speakers?|"
    r"and\s+more,\s+extra\s+\d+%\s+off|"
    r"selfie\s+monitor|magsafe.*monitor|monitor\s+cable|"
    r"hidden\s+camera|spy\s+camera|security\s+camera|ip\s+camera|"
    r"trail\s+camera|dash\s*cam|doorbell\s+camera|video\s+doorbell|"
    r"baby\s+monitor|nanny\s+cam|smoke\s+detector|surveillance|"
    r"\bRS232C?\b[^\n]{0,200}\bmonitor\b|"
    r"\bmonitor\b[^\n]{0,200}\bRS232C?\b|"
    r"\b\d{2}VL\d[A-Z0-9-]*\b|"
    r"water\s+resistant.*earbuds|open[- ]ear\s+clip[- ]on\s+earbuds|"
    r"portable\s+bluetooth(?:\s+\d+(?:\.\d+)?)?\s+speaker|"
    r"oil\s+filter|bike\s+sensor|garmin\s+speed\s+sensor|"
    r"monitor\s+audio\s+(?:silver|bronze|gold|platinum)|"
    r"energy\s+speakers?|moto\s+edge|ram\s+connect|jbl\s+go\s+\d|"
    r"network\s+tester|cable\s+tester|fluke\s+networks|"
    r"(?:sports?|swimming|running|workout|sleep)\s+"
    r"(?:wireless\s+)?(?:earbuds?|headphones?)|"
    r"bone\s*(?:&|and)?\s*(?:air\s+)?conduction|"
    r"luggage|suitcase|carry[- ]?on|tote\s+bag|"
    r"gas\s+range|electric\s+range|freestanding\s+range|"
    r"steam\s*&?\s*scrub\s+mop|steam\s+mop|\bmop\b|"
    r"memory\s+foam|pillows?|mattress|bedding|"
    r"drum\s+kit|musical\s+instrument|audition\s+speakers?|"
    r"car\s+speakers?|component\s+car\s+speakers?|"
    r"cd\s+player|"
    r"kids?\s+digital\s+camera|digital\s+camera|"
    r"energy\s+monitor|circuit\s+sensors?|"
    r"printer|air\s+duster|electric\s+air\s+blower|"
    r"milwaukee|dewalt|de\s*walt|makita|ryobi|"
    r"bosch|ridgid|porter[- ]?cable|metabo|hilti|festool|kobalt|"
    r"craftsman|skil|worx)\b",
    _re.I,
)
CONSOLE_ITEM_RE = _re.compile(
    r"\b(?:playstation|ps[345]|xbox|nintendo\s+switch|joy[- ]?con)\b",
    _re.I,
)
PC_CONTEXT_RE = _re.compile(
    r"\b(?:pc|computer|desktop|laptop|windows|mac)\b",
    _re.I,
)
MONITOR_DEAL_RE = _re.compile(r"\b(?:monitor|display)\b", _re.I)
MONITOR_SPEC_RE = _re.compile(
    r"\b(?:4k|5k|1440p|1080p|qhd|uhd|oled|ips|\d{2,3}\s*hz|"
    r"\d{2}(?:\.\d)?\s*(?:inch|inches|\"))\b",
    _re.I,
)


HEADPHONE_RE = _re.compile(r"\b(?:headphones?|earbuds?|headset)\b", _re.I)
HEADPHONE_PC_CONTEXT_RE = _re.compile(
    r"\b(?:gaming|gamer|pc|computer|desktop|laptop|7\.1|2\.4g|"
    r"mic|microphone|headset)\b",
    _re.I,
)


def _is_non_pc_headphones(title):
    """Keep PC/gaming headsets; drop general-purpose consumer headphones."""
    text = title or ""
    if not HEADPHONE_RE.search(text):
        return False
    return not HEADPHONE_PC_CONTEXT_RE.search(text)


def _is_graphics_tablet(title):
    """Drawing/graphics tablets are PC input peripherals, not mobile devices."""
    return bool(_re.search(
        r"\b(?:graphics?|drawing|pen|artist|sketch|design|signature)\s+"
        r"tablets?\b",
        title or "",
        _re.I,
    ))


def _is_tablet_deal(title):
    """Tablets are complete mobile devices, not RAM or PC components."""
    if _is_graphics_tablet(title):
        return False
    return bool(_re.search(r"\b(?:tablets?|ipad)\b", title or "", _re.I))


def _is_known_non_pc_deal(title):
    """Obvious grocery/baby/power-tool/home-audio/console/workstation items."""
    text = title or ""
    if _is_tablet_deal(text):
        return True
    if CONSOLE_ITEM_RE.search(text) and not PC_CONTEXT_RE.search(text):
        return True
    return bool(
        _is_power_tool_router(text)
        or _is_home_audio(text)
        or _is_non_pc_headphones(text)
        or KNOWN_NON_PC_DEAL_RE.search(text)
        or _is_woot_roundup(text)
        or PAPER_PRODUCT_RE.search(text)
        or SMART_HOME_RE.search(text)
        or CAR_TECH_RE.search(text)
        or OUTDOOR_SPEAKER_RE.search(text)
        or DEAL_ACCESSORY_RE.search(text)
        or FUNKO_RE.search(text)
        or APPLE_PRODUCT_RE.search(text)
        or WORKSTATION_CPU_RE.search(text)
        or DEAL_JUNK_RE.search(text)
        or deal_reports.matches_custom(text)
    )


NITRO_SYSTEM_RE = _re.compile(
    r"\b(?:acer\s+nitro\b(?!\+)|\bnitro\s+(?:v\s*)?\d)",
    _re.I,
)


def _has_negative_keyword(low):
    """Match negative keywords on word boundaries.

    Substring matching used to reject "Ryzen 9800X3D" because it contains
    "3d", and "headphones" because it contains "phone". Boundaries keep the
    filters precise without losing the broad phrases.
    """
    if NITRO_SYSTEM_RE.search(low):
        return True
    for word in SYSTEM_KEYWORDS:
        if _re.search(r"(?<![a-z0-9])" + _re.escape(word) + r"(?![a-z0-9])", low):
            return True
    return False


REDDIT_DEAL_TAGS = {
    "GPU": "gpu", "CPU": "cpu", "RAM": "memory", "MEMORY": "memory",
    "SSD": "storage", "HDD": "storage", "NVME": "storage", "PSU": "psu",
    "MOBO": "motherboard", "MOTHERBOARD": "motherboard", "CASE": "case",
    "COOLER": "cooler", "MONITOR": "monitor", "KEYBOARD": "keyboard",
    "MOUSE": "mouse", "HEADSET": "headphones", "HEADPHONES": "headphones",
    "WEBCAM": "webcam", "ROUTER": "router",
}


def _reddit_tag(title):
    match = _re.match(r"^\s*\[([A-Za-z0-9+ /-]+)\]", title or "")
    return REDDIT_DEAL_TAGS.get(match.group(1).strip().upper()) if match else None


VR_DEAL_RE = _re.compile(r"\b(?:vr headset|virtual reality|meta quest|oculus|steam deck)\b", _re.I)
NON_PC_PRODUCT_RE = _re.compile(
    r"\b(?:smart tv|led tv|oled tv|qled tv|television|projector|soundbar|home theater)\b",
    _re.I,
)


def _keyword_in_text(keyword, text):
    """Match product keywords on word edges, not inside brand words.

    Substring matching treated "The Frame" as RAM and "GTX" motor oil as a
    graphics card. Digits are allowed after a keyword so "WiFi6" still counts.
    """
    escaped = _re.escape(keyword)
    if keyword.endswith("y"):
        escaped = escaped[:-1] + r"(?:y|ies)"
    else:
        escaped += r"s?"
    return bool(_re.search(
        r"(?<![a-z0-9])" + escaped + r"(?![a-z])",
        text or "",
        _re.I,
    ))


PORTABLE_DRIVE_RE = _re.compile(
    r"\b(?:portable\s+(?:ssd|hdd|hard\s+drive|drive)|"
    r"external\s+(?:ssd|hdd|hard\s+drive|drive)|"
    r"(?:elements|expansion)\s+desktop|my\s+passport|easystore|game\s+drive)\b",
    _re.I,
)
PORTABLE_DRIVE_ACCESSORY_RE = _re.compile(
    r"\b(?:case|cover|sleeve|enclosure|shell|caddy|dock|hub)\b",
    _re.I,
)


def _is_portable_drive(title):
    """External/portable drives belong in External Storage, not Storage."""
    text = title or ""
    return bool(PORTABLE_DRIVE_RE.search(text)
                and not PORTABLE_DRIVE_ACCESSORY_RE.search(text))


UPS_TITLE_RE = _re.compile(
    r"\b(?:ups|battery\s+backup|backup\s+battery|uninterruptible)\b",
    _re.I,
)


def _is_ups_title(title):
    return bool(UPS_TITLE_RE.search(title or ""))


def _looks_like_motherboard_title(low):
    """A board title that also lists DDR5 should still be a motherboard."""
    if not _keyword_in_text("motherboard", low):
        return False
    board = _re.search(
        r"\b(?:[abhxz]\d{3}[a-z0-9-]*|lga\s*\d{3,4}|motherboard)\b", low)
    mem = _re.search(r"\b(?:ddr[45]|ram|memory)\b", low)
    return bool(board and (not mem or board.start() <= mem.start()))


def _is_cooler_with_paste(low):
    """A cooler that bundles thermal paste is still a cooler."""
    pastes = [low.find(k) for k in ("thermal paste", "thermal compound", "thermal grease")
              if low.find(k) != -1]
    cooler = low.find("cooler")
    return cooler != -1 and bool(pastes) and cooler < min(pastes)


STANDALONE_COOLER_RE = _re.compile(
    r"\b(?:"
    r"(?:aio|liquid|air|water)\b[^|,]{0,30}\bcooler\b|"
    r"\bcpu\s+(?:cooler|fan)\b|"
    r"\b(?:aio|liquid)\s+(?:cpu\s+)?cooling\b"
    r")",
    _re.I,
)
CPU_FAN_RE = _re.compile(r"\bcpu\b[^|,]{0,30}\bfan\b", _re.I)
COOLER_SYSTEM_SPEC_RES = (
    _re.compile(r"\b(?:ryzen|core\s*i[3579]|core\s*ultra|intel\s*ultra|ultra\s*[3579]|threadripper)\b", _re.I),
    _re.compile(r"\b(?:rtx|gtx|geforce|radeon|rx\s*\d{3,4})\b", _re.I),
    _re.compile(r"\b\d+\s*GB\b", _re.I),
    _re.compile(r"\b(?:ssd|nvme|hdd|hard\s+drive)\b", _re.I),
    _re.compile(r"\bwindows\s*1[01]\b", _re.I),
    _re.compile(r"\b(?:gaming\s+desktop|gaming\s+pc|desktop\s+pc|desktop\s+computer|pre-?built|tower\s+pc)\b", _re.I),
)


def _is_standalone_cooler(title):
    """True for an AIO/air cooler, not a complete system that lists one.

    A prebuilt title can include "360mm AIO" as a spec. Require a cooler head
    phrase and fewer than three independent system-spec categories so a
    genuine desktop with CPU, GPU, memory, storage or Windows stays a prebuilt.
    """
    if not STANDALONE_COOLER_RE.search(title or ""):
        return False
    categories = sum(1 for rx in COOLER_SYSTEM_SPEC_RES if rx.search(title or ""))
    return categories < 3


def _is_pc_part(title):
    low = title.lower()
    if (_is_known_non_pc_deal(title) or VR_DEAL_RE.search(low)
            or NON_PC_PRODUCT_RE.search(low)):
        return False
    if _component_category(title):
        return True
    if _is_complete_system(title):
        return True
    if _is_network_adapter(title):
        return True
    # A real monitor can share a brand name with a laptop line (Predator,
    # Omen, Legion). Resolution/refresh context makes it a PC component.
    if MONITOR_DEAL_RE.search(low) and MONITOR_SPEC_RE.search(low):
        return True
    # Laptop RAM/SSD upgrades are components, not complete systems.
    if ((_keyword_in_text("laptop", low) or _keyword_in_text("notebook", low))
            and any(_keyword_in_text(k, low) for k in
                    ("ram", "memory", "ddr4", "ddr5", "ssd", "nvme",
                     "hard drive", "hdd"))):
        return True
    if _has_negative_keyword(low):
        return False
    if _reddit_tag(title):
        return True
    has_pc = any(_keyword_in_text(k, low) for k in PC_PART_KEYWORDS)
    # PC cases are often titled just "Case"; require a case-like qualifier so
    # things like "case of 8" don't slip through.
    case_qualifiers = ("tower", "atx", "itx", "matx", "eatx", "pc case", "computer case",
                       "chassis", "tempered glass", "airflow", "mid-tower", "full-tower")
    if _keyword_in_text("case", low) and any(q in low for q in case_qualifiers):
        has_pc = True
    if not has_pc:
        return False
    # "power supply" is a common false positive (e.g. pet feeders, gadgets
    # that merely mention a dual power supply). Only treat it as a PC part
    # when the title actually looks like a power supply, unless another PC
    # keyword is also present.
    psu_terms = ("power supply", "psu")
    if any(_keyword_in_text(t, low) for t in psu_terms):
        other_pc = any(_keyword_in_text(k, low) for k in PC_PART_KEYWORDS if k not in psu_terms)
        if not other_pc:
            if not (_re.search(r"\d+\s*w\b", low)
                    or any(tok in low for tok in ("atx", "sfx", "modular", "80+", "80 plus",
                                                  "bronze", "gold", "platinum", "titanium",
                                                  "semi-modular", "full modular"))):
                return False
    return True

def _parse_price(title):
    """Pick the actual sale price, not a 'save $X' or 'was $Y' figure."""
    return parse_price(title)

DEAL_CAT_RULES = [
    ("thermal_paste", ["thermal paste", "thermal compound", "thermal grease", "thermal putty"]),
    ("cooler", ["cpu cooler", "aio cooler", "liquid cooler", "air cooler", "water cooler",
                "cpu fan", "aio pump", "liquid cooling"]),
    ("external_storage", ["nas", "network attached storage", "4-bay", "2-bay", "terramaster", "synology", "qnap",
                          "drive enclosure", "hard drive enclosure", "external storage",
                          "external drive", "external ssd", "external hdd"]),
    ("cpu", ["ryzen", "core i3", "core i5", "core i7", "core i9", "core ultra", "processor", "cpu"]),
    ("gpu", ["graphics card", "gpu", "geforce", "radeon", "rtx", "gtx", "rx 6", "rx 7", "rx 9"]),
    ("memory", ["ddr4", "ddr5", "ram", "memory"]),
    ("storage", ["ssd", "nvme", "hard drive", "hdd"]),
    ("psu", ["power supply", "psu"]),
    ("motherboard", ["motherboard"]),
    ("cooler", ["cooler", "thermal paste"]),
    ("case", ["pc case", "computer case", "tower case", "mid tower", "mid-tower", "mini tower", "full-tower", "atx case", "matx", "itx", "chassis"]),
    ("monitor", ["monitor"]),
    ("keyboard", ["keyboard"]),
    ("mouse", ["mouse"]),
    ("headphones", ["headphones", "headset", "earbuds"]),
    ("speakers", ["speaker"]),
    ("webcam", ["webcam"]),
    ("router", ["router", "mesh wifi", "mesh system", "wi-fi 7 router", "wi-fi 6 router"]),
    ("network", ["network adapter", "wifi", "wi-fi", "bluetooth adapter"]),
    ("surge_protector", ["surge protector", "surge strip", "power strip", "surge suppression"]),
    ("ups", ["ups", "battery backup", "uninterruptible"]),
    ("sound", ["sound card"]),
    ("external_storage", ["external storage", "external drive", "external ssd", "external hdd"]),
]


def _deal_category(title):
    tag_cat = _reddit_tag(title)
    if tag_cat:
        return tag_cat
    if _is_graphics_tablet(title):
        return "mouse"
    if _is_known_non_pc_deal(title):
        return "other"
    if _is_network_adapter(title):
        return "network"
    component = _component_category(title)
    if component:
        return component
    if _is_standalone_cooler(title):
        return "cooler"
    if _is_complete_system(title):
        return "prebuilt"
    if CPU_FAN_RE.search(title or ""):
        return "cooler"
    low = (title or "").lower()
    if _is_portable_drive(title):
        return "external_storage"
    if _looks_like_motherboard_title(low):
        return "motherboard"
    if _is_ups_title(title):
        return "ups"
    if _is_cooler_with_paste(low):
        return "cooler"
    for cat, kws in DEAL_CAT_RULES:
        if any(_keyword_in_text(k, low) for k in kws):
            return cat
    return "other"


def _correct_deal_category(deal):
    """Fix known keyword-order mistakes without overriding retailer labels.

    Stored snapshots keep the category they were saved with, so a deploy alone
    would not move existing motherboards/UPSes/portable drives. Only the four
    clear misroutes are corrected; a curated "Case" or "Cooler" label stays.
    """
    if not isinstance(deal, dict):
        return deal
    title = deal.get("title") or ""
    low = title.lower()
    cat = deal.get("cat")
    if _is_known_non_pc_deal(title):
        deal["cat"] = "other"
        return deal
    if _is_network_adapter(title) and cat in (None, "prebuilt", "other", "router"):
        deal["cat"] = "network"
    elif (_component_category(title) in ("case", "psu")
          and cat in (None, "prebuilt", "other")):
        deal["cat"] = _component_category(title)
    elif _is_standalone_cooler(title) and cat in (None, "prebuilt", "other", "thermal_paste"):
        deal["cat"] = "cooler"
    elif _is_complete_system(title):
        deal["cat"] = "prebuilt"
    elif CPU_FAN_RE.search(title) and cat in (None, "cpu", "case", "other", "prebuilt"):
        deal["cat"] = "cooler"
    elif _is_portable_drive(title) and cat in (
        None, "storage", "external_storage", "memory", "other"
    ):
        deal["cat"] = "external_storage"
    elif _looks_like_motherboard_title(low) and cat in (None, "memory", "storage", "cpu", "other"):
        deal["cat"] = "motherboard"
    elif _is_ups_title(title) and cat in (None, "surge_protector", "psu", "other"):
        deal["cat"] = "ups"
    elif _is_cooler_with_paste(low) and cat in (None, "thermal_paste", "other"):
        deal["cat"] = "cooler"
    return deal


# Retailer category names are more reliable than title keywords for curated
# deal pages, especially for power supplies filed under "Case".
PC_CATEGORY_RULES = [
    ("external_storage", ("external hard drive", "external storage", "network - storage", "nas")),
    ("psu", ("power suppl",)),
    ("cooler", ("water cooling", "cpu cooler", "liquid cooling", "cooling kit",
                "case fan", "fans & cooling")),
    ("thermal_paste", ("thermal paste", "thermal compound")),
    ("motherboard", ("motherboard",)),
    ("cpu", ("processor", "cpu")),
    ("gpu", ("video card", "vga", "graphics card")),
    ("memory", ("memory", "ram")),
    ("storage", ("solid state", "ssd", "hard drive", "hdd")),
    ("monitor", ("monitor",)),
    ("keyboard", ("keyboard",)),
    ("mouse", ("mouse", "mice")),
    ("headphones", ("headset", "headphone", "earbud")),
    ("speakers", ("speaker",)),
    ("webcam", ("webcam",)),
    ("router", ("router", "mesh")),
    ("network", ("network adapter", "network switch", "network -", "wifi", "wi-fi")),
    ("ups", ("ups", "battery backup")),
    ("sound", ("sound card",)),
    ("surge_protector", ("surge",)),
    ("case", ("computer case", "case")),
]

# Curated pages also carry laptops, prebuilts and accessories. Skip those
# categories before falling back to title keywords.
NON_PC_LABEL_RE = _re.compile(
    r"laptop|notebook|desktop pc|desktop computer|all-in-one|printer|"
    r"vr headset|virtual reality|tablet|usb flash|gaming chair|wearable|"
    r"television|home video|led tv|smart tv|\btvs?\b|projector|soundbar|"
    r"gift card|warranty|service plan",
    _re.I,
)

USED_DEAL_RE = _re.compile(
    r"\b(?:used|refurbished|recertified|open[ -]?box|pre[ -]?owned|returned)\b",
    _re.I,
)


def _is_non_pc_label(label):
    return bool(NON_PC_LABEL_RE.search(label or ""))


def _category_from_label(label):
    key = " ".join((label or "").lower().split())
    if not key or _is_non_pc_label(key):
        return None
    for cat, needles in PC_CATEGORY_RULES:
        if any(needle in key for needle in needles):
            return cat
    return None


def _is_used_deal(*texts):
    return any(USED_DEAL_RE.search(text or "") for text in texts)


DEAL_MERCHANTS = [
    "Amazon", "Newegg", "Best Buy", "B&H", "Walmart", "Woot", "Target", "Micro Center", "Microcenter",
    "Adorama", "Dell", "Lenovo", "HP", "eBay", "Costco", "Samsung", "Monoprice",
    "Corsair", "Logitech", "Razer", "Newegg Business",
]


def _canonical_deal_key(link):
    """Ignore tracking parameters so the same deal is only listed once."""
    try:
        parts = urlsplit(link)
    except ValueError:
        return (link or "").strip().lower()
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = (parts.path or "").rstrip("/").lower()
    return host + path


STRONG_PC_RE = _re.compile(
    r"\b(?:ryzen|core i[3579]|core ultra|geforce|rtx|gtx|radeon|rx\s*\d{3,4}|"
    r"arc [ab]\d{3}|graphics card|ddr[45]|ram|memory|ssd|nvme|hard drive|hdd|"
    r"motherboard|psu|power supply|monitor|keyboard|mouse|headset|headphones|"
    r"earbuds|webcam|router|mesh wifi|orbi|eero|deco|access point|network adapter|"
    r"pc case|computer case|chassis|mid tower|mid-tower|full tower|cpu cooler|"
    r"aio cooler|liquid cooler|thermal paste)\b",
    _re.I,
)
STRONG_PC_EXCLUDE_RE = _re.compile(
    r"motor oil|synthetic|engine oil|camera|microscope|tracker|mini desktop|"
    r"party speaker|soundbar|portable speaker|turntable|projector",
    _re.I,
)


def _is_strong_pc_deal(title):
    """A tighter filter for general-purpose deal feeds.

    Slickdeals queries are already PC-specific; broad feeds need a real
    component keyword and a guard against lookalikes such as GTX motor oil.
    """
    if _is_known_non_pc_deal(title):
        return False
    if _is_complete_system(title):
        return True
    if STRONG_PC_EXCLUDE_RE.search(title or ""):
        return False
    return bool(_reddit_tag(title) or STRONG_PC_RE.search(title or ""))


def _deal_merchant(title, desc="", default="Slickdeals"):
    text = f"{title} {desc}"
    for name in DEAL_MERCHANTS:
        if _re.search(r"\b" + _re.escape(name) + r"\b", text, _re.I):
            return name
    return default


def _deal_image(desc):
    m = _re.search(r'<img[^>]+src=["\'](https://[^"\']+)["\']', desc or "", _re.I)
    if m:
        return m.group(1).replace("&amp;", "&")
    m = _re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\'](https://[^"\']+)["\']', desc or "", _re.I)
    return m.group(1).replace("&amp;", "&") if m else None


def _deal_model_key(title, price):
    """Catch the same listing reposted with a different title/link.

    Only distinctive model tokens are used, never common spec tokens such as
    "rtx5070" or "ddr5", so two different cards at the same price are kept.
    """
    if price is None:
        return None
    spec = _re.compile(r"^(?:rtx|gtx|rx|arc|ddr|pcie|atx|wifi|gen|usb|hdmi|dp)\d", _re.I)
    candidates = []
    for token in _re.findall(r"[A-Za-z0-9][A-Za-z0-9-]{3,}", title or ""):
        low = token.lower()
        if not (_re.search(r"[a-z]", low) and _re.search(r"\d", low)):
            continue
        if _re.fullmatch(r"\d+x\d+", low) or spec.match(low) or _re.fullmatch(r"\d+(?:gb|tb|hz|w|mm)", low):
            continue
        candidates.append(low)
    if not candidates:
        return None
    model = max(candidates, key=len)
    if len(model) < 5:
        return None
    return f"model|{_deal_category(title)}|{model}|{round(float(price), 2)}"


PART_MATCH_MIN_CONFIDENCE = 0.9
PART_MATCH_CATS = ("storage", "memory", "psu", "case")
PART_MODEL_STOPWORDS = {
    "a", "an", "and", "atx", "case", "desktop", "dimm", "drive", "ddr", "ddr2",
    "ddr3", "ddr4", "ddr5", "ecc", "edition", "external", "for", "gb", "gen",
    "hdd", "internal", "itx", "kit", "laptop", "matx", "memory", "micro",
    "mhz", "mini", "m2", "non", "nvme", "of", "pc", "pcie", "power", "psu",
    "ram", "registered", "s", "sata", "series", "solid", "state", "supply",
    "tb", "the", "tower", "udimm", "unbuffered", "w", "watt", "watts",
    "with", "without", "gold", "platinum", "titanium", "bronze", "plus", "80",
    "ai", "best", "computing", "duty", "for", "gaming", "heavy", "max",
    "maximum", "read", "seq", "sequential", "speed", "speeds", "to", "up",
    "workstation", "workstations", "write",
}
PART_MODEL_SPEC_RE = _re.compile(
    r"\b(?:pcie|gen|ddr)\s*\d+(?:\.\d+)?\b|"
    r"\b\d+(?:\.\d+)?\s*(?:ghz|mhz|gbps|mb/s|v)\b|"
    r"\bm\.?\s*2(?:[-\s]\d+)?\b|"
    r"\bx\d+\b|"
    r"\batx\s*\d+(?:\.\d+)?\b",
    _re.I,
)
PART_BRAND_ALIASES = {
    "western digital": ("western digital", "wd"),
    "g.skill": ("g.skill", "g skill", "gskill"),
    "cooler master": ("cooler master", "coolermaster"),
    "teamgroup": ("teamgroup", "team group"),
    "sk hynix": ("sk hynix", "hynix"),
    "silicon power": ("silicon power", "sp"),
}


def _compact_identity(text):
    return _re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def _identity_tokens(text):
    text = _re.sub(r"(?<=\d)\s*(?:gb|tb|w)\b", r" \g<0>", (text or "").lower())
    return _re.findall(r"[a-z0-9]+", text)


def _title_capacities_gb(text):
    """Capacity in GB, including 2x16GB kit notation, without unit confusion."""
    found = set()
    for count, size, unit in _re.findall(
        r"\b(\d+)\s*x\s*(\d+(?:\.\d+)?)\s*(tb|gb)\b", text or "", _re.I
    ):
        found.add(float(size) * (1000 if unit.lower() == "tb" else 1))
        found.add(float(count) * float(size) * (1000 if unit.lower() == "tb" else 1))
    for size, unit in _re.findall(r"\b(\d+(?:\.\d+)?)\s*(tb|gb)\b", text or "", _re.I):
        found.add(float(size) * (1000 if unit.lower() == "tb" else 1))
    return found


def _title_wattages(text):
    return {
        int(value)
        for value in _re.findall(r"\b(\d{3,4})\s*(?:w|watts?)\b", text or "", _re.I)
    }


def _title_ddr_generation(text):
    match = _re.search(r"\bddr\s*([345])\b", text or "", _re.I)
    return f"DDR{match.group(1)}" if match else None


def _model_tokens(name, brand):
    # Retailer names often append marketing copy and SKUs after a comma. The
    # product identity is the segment before it.
    text = (name or "").split(",")[0].lower()
    for alias in PART_BRAND_ALIASES.get((brand or "").lower(), (brand or "",)):
        text = text.replace(alias.lower(), " ")
    text = _re.sub(r"\b\d+(?:\.\d+)?\s*(?:tb|gb|w)\b", " ", text)
    text = PART_MODEL_SPEC_RE.sub(" ", text)
    tokens = []
    for token in _identity_tokens(text):
        if token in PART_MODEL_STOPWORDS:
            continue
        # Ripjaws 4/5/V and similar one-character series markers are part of
        # the product identity, not noise.
        if len(token) < 2 and not (token.isdigit() or token == "v"):
            continue
        tokens.append(token)
    return tuple(dict.fromkeys(tokens))


def _brand_in_title(brand, title):
    aliases = PART_BRAND_ALIASES.get((brand or "").lower(), (brand or "",))
    compact_title = _compact_identity(title)
    title_tokens = set(_identity_tokens(title))
    for alias in aliases:
        compact = _compact_identity(alias)
        if not compact:
            continue
        if len(compact) <= 3:
            if compact in title_tokens:
                return True
        elif compact in compact_title:
            return True
    return False


def _build_extra_part_index(cache):
    """Index storage/memory/PSU/case product families by brand and model."""
    by_brand = {}
    for cat in PART_MATCH_CATS:
        groups = {}
        for row in cache.get(cat, []) or []:
            if not isinstance(row, dict) or not row.get("name"):
                continue
            slug = part_slug(row["name"])
            group = groups.get(slug)
            if group is None:
                group = groups[slug] = {
                    "cat": cat,
                    "name": row["name"],
                    "slug": slug,
                    "brand": row.get("brand") or "",
                    "price": row.get("price"),
                    "capacities": set(),
                    "wattages": set(),
                    "generations": set(),
                    "tokens": (),
                }
            if group["price"] is None and row.get("price") is not None:
                group["price"] = row.get("price")
            if row.get("capacity_gb"):
                group["capacities"].add(float(row["capacity_gb"]))
            if row.get("wattage"):
                group["wattages"].add(int(row["wattage"]))
            if row.get("module_type"):
                group["generations"].add(str(row["module_type"]).upper())
        for group in groups.values():
            if not group["brand"]:
                continue
            tokens = _model_tokens(group["name"], group["brand"])
            if not tokens:
                continue
            group["tokens"] = tokens
            key = (group["brand"] or "").lower()
            by_brand.setdefault(key, []).append(group)
    return by_brand


def _match_extra_part(title, cat, index):
    """Match a deal to a product-family page only when the identity is exact."""
    by_brand = index
    if not by_brand:
        return None
    tokens = set(_identity_tokens(title))
    capacities = _title_capacities_gb(title)
    total_capacity = max(capacities) if capacities else None
    wattages = _title_wattages(title)
    generation = _title_ddr_generation(title)
    best = None
    for brand, groups in by_brand.items():
        if not _brand_in_title(brand, title):
            continue
        for group in groups:
            group_cat = group["cat"]
            if cat and cat not in ("other", group_cat):
                continue
            if not set(group["tokens"]).issubset(tokens):
                continue
            if group_cat == "memory":
                # A family page that mixes DDR3/DDR4/DDR5 variants would show
                # the wrong generation next to this deal.
                if not generation or group["generations"] != {generation}:
                    continue
                if group["capacities"] and total_capacity not in group["capacities"]:
                    continue
            elif group_cat == "storage":
                if group["capacities"] and total_capacity not in group["capacities"]:
                    continue
            elif group_cat == "psu":
                if not wattages or (group["wattages"] and not (wattages & group["wattages"])):
                    continue
            if best is None or len(group["tokens"]) > len(best["tokens"]):
                best = group
    if not best:
        return None
    confidence = 0.95
    if confidence < PART_MATCH_MIN_CONFIDENCE:
        return None
    return {
        "cat": best["cat"],
        "name": best["name"],
        "slug": best["slug"],
        "price": best["price"],
        "confidence": confidence,
    }


_DEAL_PART_INDEX_CACHE = {}


def _deal_part_index(region="us"):
    cache = get_data(region=region) or {}
    version = cache.get("_saved_at") or id(cache)
    cache_key = (region, version)
    cached = _DEAL_PART_INDEX_CACHE.get(cache_key)
    if cached is not None:
        return cached
    cpu, gpu = {}, {}
    for row in cache.get("cpus", []) or []:
        key = cpu_model_key(row.get("name") or "")
        if key and key not in cpu and row.get("name"):
            cpu[key] = row
    for row in cache.get("gpus", []) or []:
        key = gpu_model_key(row.get("name") or "")
        if key and row.get("name"):
            gpu.setdefault(key, []).append(row)
    index = (cpu, gpu, _build_extra_part_index(cache))
    if len(_DEAL_PART_INDEX_CACHE) > 8:
        _DEAL_PART_INDEX_CACHE.clear()
    _DEAL_PART_INDEX_CACHE[cache_key] = index
    return index


def _match_deal_part(deal, index):
    title = deal.get("title") or ""
    cat = deal.get("cat")
    if _is_complete_system(title):
        return None
    cpu, gpu, *rest = index
    if cat in (None, "other", "gpu"):
        gpu_key = gpu_model_key(title)
        if gpu_key and gpu_key in gpu:
            candidates = gpu[gpu_key]
            vram_match = _re.search(r"\b(\d+)\s*GB\b", title, _re.I)
            vram = int(vram_match.group(1)) if vram_match else None
            row = None
            if vram is not None:
                exact = [r for r in candidates if r.get("vram_gb") == vram]
                if len(exact) == 1:
                    row = exact[0]
            elif len(candidates) == 1:
                row = candidates[0]
            if row is not None:
                return {"cat": "gpu", "name": row.get("name"),
                        "slug": part_slug(row.get("name") or ""),
                        "price": row.get("price")}
    if cat in (None, "other", "cpu"):
        cpu_key = cpu_model_key(title)
        if cpu_key and cpu_key in cpu:
            row = cpu[cpu_key]
            return {"cat": "cpu", "name": row.get("name"),
                    "slug": part_slug(row.get("name") or ""),
                    "price": row.get("price")}
    if cat in (None, "other") or rest:
        return _match_extra_part(title, cat, rest[0]) if rest else None
    return None


def _deal_title_key(title, price):
    text = _re.sub(r"\$[\d,.]+", " ", (title or "").lower())
    text = " ".join(_re.sub(r"[^a-z0-9]+", " ", text).split()[:14])
    if not text:
        return None
    return f"title|{text}|{round(float(price), 2) if price is not None else 'na'}"


def _deal_product_key(title, source):
    """Price-independent key so reposts of the same product collapse.

    The normal title key includes the price, which lets the same product slip
    in twice when one post parses the sale price and the other parses MSRP.
    """
    text = _re.sub(r"\$[\d,.]+", " ", (title or "").lower())
    words = _re.sub(r"[^a-z0-9]+", " ", text).split()[:14]
    if len(words) < 6:
        return None
    return f"product|{(source or '').strip().lower()}|{' '.join(words)}"


def _dedupe_deals(deals):
    """Collapse stored/served reposts, keeping the lower-priced listing."""
    result = []
    index = {}
    for deal in deals or []:
        if not isinstance(deal, dict):
            continue
        key = _deal_product_key(deal.get("title"), deal.get("source"))
        if not key:
            result.append(deal)
            continue
        pos = index.get(key)
        if pos is None:
            index[key] = len(result)
            result.append(deal)
            continue
        existing = result[pos]
        old_price = existing.get("price")
        new_price = deal.get("price")
        try:
            old_value = float(old_price) if old_price is not None else None
            new_value = float(new_price) if new_price is not None else None
        except (TypeError, ValueError):
            old_value = new_value = None
        if new_value is not None and (old_value is None or new_value < old_value):
            merged = dict(existing)
            for k, v in deal.items():
                if k in ("was_price", "discount_pct"):
                    continue
                if v in (None, ""):
                    continue
                if k == "cat" and v == "other" and existing.get("cat"):
                    continue
                merged[k] = v
            if deal.get("was_price") not in (None, ""):
                merged["was_price"] = deal.get("was_price")
            price, was_price, discount = _healthy_prices(
                merged.get("price"), merged.get("was_price")
            )
            merged["price"] = price
            merged["was_price"] = was_price
            merged["discount_pct"] = discount
            result[pos] = merged
    return result


def _deal_discount(deal):
    """Percentage off when a retailer supplied a real original price."""
    price = _finite_float(deal.get("price"))
    was_price = _finite_float(deal.get("was_price"))
    if price is None or was_price is None:
        return None
    if was_price <= 0 or price >= was_price:
        return None
    return round((was_price - price) / was_price * 100, 1)


DIRECT_RETAILER_HOSTS = {
    "amazon.com", "newegg.com", "microcenter.com", "bhphotovideo.com",
    "bestbuy.com", "walmart.com", "woot.com", "target.com", "adorama.com",
    "ebay.com", "costco.com", "samsung.com", "dell.com", "lenovo.com",
    "hp.com", "monoprice.com", "corsair.com", "logitech.com", "razer.com",
    "neweggbusiness.com",
}


def _is_direct_deal(deal):
    link = _safe_http_url(deal.get("link"))
    if not link:
        return False
    host = (urlsplit(link).hostname or "").lower()
    source = deal.get("source")
    if source == "Newegg":
        return host == "newegg.com" or host.endswith(".newegg.com")
    if source == "Micro Center":
        return host == "microcenter.com" or host.endswith(".microcenter.com")
    return any(host == domain or host.endswith("." + domain)
               for domain in DIRECT_RETAILER_HOSTS)


def _exact_retailer_url(row, region="us"):
    """Return a product-specific retailer URL when the imported row has one.

    Imported Newegg links are US listings; do not show them on a UK/CA/AU/DE
    page where they would be mistaken for local inventory.
    """
    if region != "us":
        return None
    for key in ("link", "price_link"):
        link = _safe_http_url(row.get(key))
        if not link:
            continue
        host = (urlsplit(link).hostname or "").lower()
        if host == "pcpartpicker.com" or host.endswith(".pcpartpicker.com"):
            continue
        return link
    return None


def _retailer_label(row):
    if row.get("price_link"):
        return row.get("price_source") or "Retailer"
    source = (row.get("source") or "").strip()
    for label in ("Newegg", "Micro Center", "Amazon", "B&H", "Best Buy"):
        if label.lower() in source.lower():
            return label
    return source or "Retailer"


EXTRA_DEAL_FEEDS = [
    ("TechBargains", "https://www.techbargains.com/rss.xml"),
    ("DealNews", "https://www.dealnews.com/?rss=1"),
    ("Ben's Bargains", "https://www.bensbargains.com/rss.xml"),
]

NEWEGG_DEAL_API = "https://www.newegg.com/api/Common/TomorrowShellShocker"
NEWEGG_IMAGE_BASE = "https://c1.neweggimages.com/NeweggImage/ProductImageCompressAll200/"
MICROCENTER_DEAL_URLS = [
    "https://www.microcenter.com/search/search_results.aspx?fq=Micro+Center+Deals:Top+Deals",
    "https://www.microcenter.com/search/search_results.aspx?fq=Micro+Center+Deals:Specials",
]
FEED_MAX_BYTES = 8 * 1024 * 1024
NEWEGG_PAYLOAD_MAX_BYTES = 2 * 1024 * 1024


def _read_json_response(response, max_bytes=FEED_MAX_BYTES):
    """Decode a JSON response with a bounded read, tolerating simple test doubles."""
    raw = http_limits.read_bytes(response, max_bytes=max_bytes)
    if not raw and callable(getattr(response, "json", None)):
        return response.json()
    return json.loads(raw.decode("utf-8-sig", errors="replace"))


def _looks_like_bot_challenge(html):
    """True for Cloudflare/anti-bot interstitial pages rather than content."""
    text = str(html or "").lower()
    return (
        "just a moment..." in text
        or "cf-chl" in text
        or "automated bot check in progress" in text
        or "worker_challenge" in text
    )


def _add_deal(deals, seen, title, link, desc, pub, source, default_merchant,
              require_strong=False, price=None, image=None, cat=None,
              was_price=None, badge=None, require_pc=True):
    def _text(value):
        if value is None:
            return ""
        return value.strip() if isinstance(value, str) else str(value).strip()

    title = _text(title)
    link = _text(link)
    desc = _text(desc)
    pub = _text(pub)
    if not title or not link:
        return
    if not (link.startswith("http://") or link.startswith("https://")):
        return
    if _is_known_non_pc_deal(title):
        return
    if _is_used_deal(title, desc):
        return
    if require_pc and not _is_pc_part(title):
        return
    if require_strong and not _is_strong_pc_deal(title):
        return

    if price is None:
        price = _parse_price(title) or _parse_price(desc)
    else:
        try:
            price = float(price)
        except (TypeError, ValueError):
            price = None
        if price is not None and price <= 0:
            price = None
    try:
        was_price = float(was_price) if was_price is not None else None
    except (TypeError, ValueError):
        was_price = None
    price, was_price, discount_pct = _healthy_prices(price, was_price)
    badge = (badge or "").strip() or None
    image = (image or "").strip() or None
    final_cat = cat or _deal_category(title)

    link_key = _canonical_deal_key(link)
    title_key = _deal_title_key(title, price)
    model_key = _deal_model_key(title, price)
    product_key = _deal_product_key(title, source)
    if link_key in seen:
        existing = deals[seen[link_key]]
        if price and not existing.get("price"):
            existing.update({"price": price, "desc": desc or existing.get("desc"),
                             "image": image or existing.get("image") or _deal_image(desc),
                             "pubDate": pub or existing.get("pubDate")})
        if was_price and not existing.get("was_price"):
            existing["was_price"] = was_price
            existing["discount_pct"] = discount_pct
        if badge and not existing.get("badge"):
            existing["badge"] = badge
        if image and not existing.get("image"):
            existing["image"] = image
        if cat and existing.get("cat") in (None, "other"):
            existing["cat"] = cat
        return
    if product_key and product_key in seen:
        pos = seen[product_key]
        existing = deals[pos]
        try:
            old_value = float(existing.get("price")) if existing.get("price") is not None else None
            new_value = float(price) if price is not None else None
        except (TypeError, ValueError):
            old_value = new_value = None
        if new_value is not None and (old_value is None or new_value < old_value):
            merged = dict(existing)
            merged.update({
                "title": title,
                "link": link,
                "desc": desc or existing.get("desc"),
                "price": new_value,
                "was_price": was_price,
                "discount_pct": discount_pct,
                "image": image or existing.get("image") or _deal_image(desc),
                "pubDate": pub or existing.get("pubDate"),
            })
            if badge:
                merged["badge"] = badge
            if existing.get("cat") in (None, "other") and final_cat:
                merged["cat"] = final_cat
            deals[pos] = merged
            seen[link_key] = pos
        return
    if (title_key and title_key in seen) or (model_key and model_key in seen):
        return

    seen[link_key] = len(deals)
    if title_key:
        seen[title_key] = len(deals)
    if model_key:
        seen[model_key] = len(deals)
    if product_key:
        seen[product_key] = len(deals)
    deals.append({
        "title": title,
        "link": link,
        "desc": desc,
        "pubDate": pub,
        "price": price,
        "cat": final_cat,
        "merchant": _deal_merchant(title, desc, default_merchant),
        "source": source,
        "image": image or _deal_image(desc),
        "was_price": was_price,
        "discount_pct": discount_pct,
        "badge": badge,
    })


def _fetch_rss_deals(source, url, deals, seen):
    response = None
    try:
        import requests
        response = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) pcparts-deal-finder/1.0"},
            timeout=8,
            stream=True,
        )
        response.raise_for_status()
        content = http_limits.read_bytes(response, max_bytes=FEED_MAX_BYTES)
        root = ET.fromstring(content)
    except Exception as exc:
        return 0, str(exc)
    finally:
        if response is not None:
            http_limits.close_response(response)
    before = len(deals)
    for item in root.findall(".//item"):
        _add_deal(
            deals, seen,
            item.findtext("title"), item.findtext("link"), item.findtext("description"),
            item.findtext("pubDate"), source, source, require_strong=True,
        )
    return len(deals) - before, None


def _fetch_slickdeals_query(query, deals, seen, source, merchant):
    """Fetch one Slickdeals RSS search as a fallback for a blocked retailer."""
    response = None
    try:
        import requests
        url = (
            "https://slickdeals.net/newsearch.php?src=SearchBarV2&q="
            + str(query).strip().replace(" ", "+")
            + "&searcharea=deals&searchin=first&rss=1"
        )
        response = requests.get(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "pcparts-deal-finder/1.0"
                )
            },
            timeout=10,
            stream=True,
        )
        response.raise_for_status()
        content = http_limits.read_bytes(response, max_bytes=FEED_MAX_BYTES)
        root = ET.fromstring(content)
    except Exception as exc:
        return 0, str(exc)
    finally:
        if response is not None:
            http_limits.close_response(response)
    aliases = [str(merchant).lower()]
    if str(merchant).lower() == "micro center":
        aliases.extend(("microcenter", "micro center"))
    before = len(deals)
    for item in root.findall(".//item"):
        title = item.findtext("title") or ""
        desc = item.findtext("description") or ""
        text = f"{title} {desc}".lower()
        if not any(alias in text for alias in aliases):
            continue
        _add_deal(
            deals, seen,
            title, item.findtext("link"),
            desc, item.findtext("pubDate"),
            source, merchant, require_strong=True,
        )
    count = len(deals) - before
    if not count:
        return 0, f"Slickdeals returned no usable {merchant} deals"
    return count, None


def _parse_newegg_deals(payload, deals, seen, now=None):
    """Parse Newegg's Shell Shocker JSON into the deal feed."""
    if not isinstance(payload, dict):
        return
    stamp = now or datetime.now(timezone.utc).isoformat()
    entries = payload.get("TodayItems")
    if not isinstance(entries, list):
        return
    for entry in entries:
        try:
            if not isinstance(entry, dict):
                continue
            base = entry.get("ItemBase")
            if not isinstance(base, dict):
                continue
            item = str(base.get("Item") or "").strip()
            description = base.get("Description")
            if not isinstance(description, dict):
                description = {}
            title = (description.get("Title") or description.get("ProductName")
                     or description.get("ShortTitle") or "")
            title = " ".join(str(title).split())
            if not item or not title:
                continue
            if base.get("Instock") in (False, 0, "0", "false", "False"):
                continue
            if base.get("CanPreorder") or base.get("CanPreLaunch"):
                continue
            try:
                price = float(base.get("FinalPrice"))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(price) or price <= 0:
                continue

            category = base.get("Category")
            subcategory = base.get("Subcategory")
            category = category if isinstance(category, dict) else {}
            subcategory = subcategory if isinstance(subcategory, dict) else {}
            label = (
                f"{category.get('RealCategoryName') or ''} "
                f"{subcategory.get('RealSubCategoryDescription') or ''}"
            )
            if _is_non_pc_label(label):
                if not _is_complete_system(title):
                    continue
                cat = "prebuilt"
            else:
                cat = _category_from_label(label)
            if not cat:
                if not _is_pc_part(title):
                    continue
                cat = _deal_category(title)
                if cat == "other":
                    continue

            was_price = None
            for key in ("OriginalUnitPrice", "UnitCost"):
                try:
                    candidate = float(base.get(key))
                except (TypeError, ValueError):
                    continue
                if math.isfinite(candidate) and candidate > price:
                    was_price = candidate
                    break

            image_data = base.get("Image")
            image_data = image_data if isinstance(image_data, dict) else {}
            normal_image = image_data.get("Normal")
            normal_image = normal_image if isinstance(normal_image, dict) else {}
            image_name = normal_image.get("ImageName") or base.get("ItemCellImageName") or ""
            image_name = str(image_name)
            image = (NEWEGG_IMAGE_BASE + image_name) if image_name else None
            badge = "Lowest price in 30 days" if base.get("IsLowestPrice") else "Shell Shocker"
            if entry.get("IsShellShockerBackUpItem"):
                badge = "Shell Shocker backup"
            bullet_text = description.get("BulletDescription") or ""
            bullet_lines = str(bullet_text).splitlines()
            bullet = bullet_lines[0].strip() if bullet_lines else ""
            bullet = _re.sub(r"<[^>]+>", " ", bullet)
            bullet = " ".join(bullet.split())

            _add_deal(
                deals, seen, title, f"https://www.newegg.com/p/{item}", bullet, stamp,
                "Newegg", "Newegg", price=price, image=image, cat=cat,
                was_price=was_price, badge=badge, require_pc=False,
            )
        except Exception as exc:
            logger.warning("skipped malformed Newegg deal record: %s", exc)
            continue


NEWEGG_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.newegg.com/",
    "Origin": "https://www.newegg.com",
    "X-Requested-With": "XMLHttpRequest",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
    "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}


def _newegg_payload():
    """Return the Shell Shocker JSON, warming a browser session when possible."""
    errors = []
    response = None
    warm = None
    try:
        import requests
        session = requests.Session()
        session.headers.update(NEWEGG_HEADERS)
        try:
            warm = session.get(
                "https://www.newegg.com/",
                headers={
                    "Accept": (
                        "text/html,application/xhtml+xml,application/xml;q=0.9,"
                        "image/avif,image/webp,*/*;q=0.8"
                    )
                },
                timeout=10,
                stream=True,
            )
        except Exception:
            pass
        finally:
            if warm is not None:
                http_limits.close_response(warm)
        response = session.get(NEWEGG_DEAL_API, timeout=15, stream=True)
        response.raise_for_status()
        return _read_json_response(
            response, max_bytes=NEWEGG_PAYLOAD_MAX_BYTES
        ), None
    except Exception as exc:
        errors.append(str(exc))
    finally:
        if response is not None:
            http_limits.close_response(response)
    response = None
    try:
        import cloudscraper
        scraper = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "mobile": False}
        )
        response = scraper.get(
            NEWEGG_DEAL_API, headers=NEWEGG_HEADERS, timeout=25, stream=True
        )
        response.raise_for_status()
        return _read_json_response(
            response, max_bytes=NEWEGG_PAYLOAD_MAX_BYTES
        ), None
    except Exception as exc:
        errors.append(str(exc))
    finally:
        if response is not None:
            http_limits.close_response(response)
    return None, " | ".join(errors[:2])


def _fetch_newegg_deals(deals, seen):
    """Fetch Newegg Shell Shocker; fall back to Slickdeals if Newegg blocks us."""
    payload, error = _newegg_payload()
    if payload is not None:
        before = len(deals)
        _parse_newegg_deals(payload, deals, seen)
        count = len(deals) - before
        if count:
            return count, None, None
    fallback_count, fallback_error = _fetch_slickdeals_query(
        "newegg", deals, seen, "Newegg", "Newegg",
    )
    if fallback_count:
        return (
            fallback_count,
            None,
            "Newegg API unavailable; using Slickdeals feed",
        )
    return (
        0,
        f"{error or 'Newegg API returned no usable deals'} | "
        f"Slickdeals fallback: {fallback_error}",
        None,
    )


def _parse_microcenter_deals(html, deals, seen, now=None):
    """Parse Micro Center's rendered deal grid into the deal feed."""
    try:
        from bs4 import BeautifulSoup
    except Exception:
        return
    stamp = now or datetime.now(timezone.utc).isoformat()
    try:
        soup = BeautifulSoup(html or "", "html.parser")
    except Exception:
        return

    for card in soup.select(".product_wrapper"):
        link_el = (card.select_one(".pDescription .h2 a")
                   or card.select_one("a.productClickItemV2"))
        if not link_el:
            continue
        meta_el = (card.select_one("a.productClickItemV2[data-category]")
                   or link_el)
        title = " ".join(link_el.get_text(" ", strip=True).split())
        if not title:
            title = " ".join((link_el.get("data-name")
                              or meta_el.get("data-name") or "").split())
        href = (link_el.get("href") or meta_el.get("href") or "").strip()
        if not title or not href:
            continue
        label = (link_el.get("data-category")
                 or meta_el.get("data-category") or "").strip()
        if _is_non_pc_label(label):
            continue

        cat = _category_from_label(label)
        if not cat:
            if not _is_pc_part(title):
                continue
            cat = _deal_category(title)
            if cat == "other":
                continue

        price = None
        price_el = card.select_one("[itemprop='price']")
        if price_el:
            price = _parse_price(price_el.get_text(" ", strip=True))
        if price is None:
            price = _parse_price(link_el.get("data-price") or "")
        if price is None:
            price_attribute = (link_el.get("data-price")
                               or meta_el.get("data-price") or "")
            if price_attribute:
                price = _finite_float(price_attribute)
        if price is None or price <= 0:
            continue

        was_el = card.select_one(".standardDiscount strike")
        was_price = _parse_price(was_el.get_text(" ", strip=True)) if was_el else None

        img = card.select_one("img.SearchResultProductImage") or card.select_one("img")
        image = (img.get("src") or img.get("data-src") or "").strip() if img else ""
        if image.startswith("//"):
            image = "https:" + image
        elif image.startswith("/"):
            image = "https://www.microcenter.com" + image

        stock_el = card.select_one(".availabilityTrunc")
        stock = stock_el.get_text(" ", strip=True) if stock_el else ""
        if _re.search(r"out of stock|sold out|no longer available", stock, _re.I):
            continue

        badge_el = card.select_one(".highlight")
        badge = badge_el.get_text(" ", strip=True) if badge_el else ""
        features = [li.get_text(" ", strip=True) for li in card.select(".features li")]
        desc = " · ".join(feature for feature in features[:2] if feature)

        link = href if href.startswith("http") else "https://www.microcenter.com" + (
            href if href.startswith("/") else "/" + href
        )
        _add_deal(
            deals, seen, title, link, desc, stamp, "Micro Center", "Micro Center",
            price=price, image=image or None, cat=cat, was_price=was_price,
            badge=badge or None, require_pc=False,
        )


def _fetch_microcenter_direct(deals, seen):
    try:
        import cloudscraper
        scraper = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "mobile": False}
        )
    except Exception as exc:
        return 0, f"cloudscraper unavailable: {exc}", None
    before = len(deals)
    errors = []
    for url in MICROCENTER_DEAL_URLS:
        response = None
        try:
            response = scraper.get(
                url,
                timeout=25,
                stream=True,
                headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Referer": "https://www.microcenter.com/",
                },
            )
            response.raise_for_status()
            html = http_limits.read_text(response)
            if _looks_like_bot_challenge(html):
                raise RuntimeError("Micro Center returned a bot-check page")
        except Exception as exc:
            errors.append(str(exc))
            continue
        finally:
            if response is not None:
                http_limits.close_response(response)
        _parse_microcenter_deals(html, deals, seen)
    count = len(deals) - before
    if count:
        note = (
            f"{len(errors)}/{len(MICROCENTER_DEAL_URLS)} pages failed"
            if errors else None
        )
        return count, None, note
    if errors:
        return 0, " | ".join(errors[:2]), None
    return 0, None, None


def _fetch_microcenter_deals(deals, seen):
    count, error, note = _fetch_microcenter_direct(deals, seen)
    if count:
        return count, None, note
    fallback_count, fallback_error = _fetch_slickdeals_query(
        "micro center", deals, seen, "Micro Center", "Micro Center",
    )
    if fallback_count:
        return (
            fallback_count,
            None,
            "Direct pages unavailable; using Slickdeals feed",
        )
    return (
        0,
        f"{error or 'Direct pages returned no usable deals'} | "
        f"Slickdeals fallback: {fallback_error}",
        None,
    )


REDDIT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36 pcparts-deal-finder/1.0"
)
REDDIT_ANON_URL = "https://www.reddit.com/r/buildapcsales/new.json?limit=100"
REDDIT_OAUTH_URL = (
    "https://oauth.reddit.com/r/buildapcsales/new?limit=100&raw_json=1"
)


def _reddit_access_token():
    """Return an app-only OAuth token when Reddit credentials are configured."""
    client_id = (os.environ.get("REDDIT_CLIENT_ID") or "").strip()
    client_secret = (os.environ.get("REDDIT_CLIENT_SECRET") or "").strip()
    if not (client_id and client_secret):
        return None, None
    user_agent = (
        os.environ.get("REDDIT_USER_AGENT") or "pcparts-deal-finder/1.0"
    ).strip()
    response = None
    try:
        import requests
        response = requests.post(
            "https://www.reddit.com/api/v1/access_token",
            auth=(client_id, client_secret),
            data={"grant_type": "client_credentials"},
            headers={"User-Agent": user_agent},
            timeout=10,
            stream=True,
        )
        response.raise_for_status()
        data = _read_json_response(response, max_bytes=64 * 1024)
        token = (data or {}).get("access_token")
        if not token:
            return None, "Reddit OAuth returned no access token"
        return token, None
    except Exception as exc:
        return None, str(exc)
    finally:
        if response is not None:
            http_limits.close_response(response)


def _fetch_reddit_deals(deals, seen):
    """Fetch r/buildapcsales through OAuth when configured, else anonymous JSON."""
    token = None
    response = None
    try:
        import requests
        token, token_error = _reddit_access_token()
        if token_error:
            return 0, f"Reddit OAuth failed: {token_error}", None
        if token:
            response = requests.get(
                REDDIT_OAUTH_URL,
                headers={
                    "Authorization": f"bearer {token}",
                    "User-Agent": REDDIT_UA,
                    "Accept": "application/json",
                },
                timeout=12,
                stream=True,
            )
            note = "Reddit OAuth"
        else:
            response = requests.get(
                REDDIT_ANON_URL,
                headers={"User-Agent": REDDIT_UA, "Accept": "application/json"},
                timeout=8,
                stream=True,
            )
            note = None
        response.raise_for_status()
        payload = _read_json_response(response, max_bytes=FEED_MAX_BYTES)
        if not isinstance(payload, dict):
            return 0, "invalid Reddit response", note
    except Exception as exc:
        message = str(exc)
        if "403" in message and not token:
            message = (
                "Reddit blocked anonymous JSON; set REDDIT_CLIENT_ID and "
                "REDDIT_CLIENT_SECRET"
            )
        return 0, message, None
    finally:
        if response is not None:
            http_limits.close_response(response)

    data = payload.get("data")
    if not isinstance(data, dict):
        return 0, "invalid Reddit response", note
    children = data.get("children")
    if not isinstance(children, list):
        return 0, "invalid Reddit response", note
    before = len(deals)
    for child in children:
        try:
            if not isinstance(child, dict):
                continue
            post = child.get("data")
            if not isinstance(post, dict):
                continue
            title = post.get("title")
            if not isinstance(title, str) or not _is_strong_pc_deal(title):
                continue
            link = post.get("url")
            if not isinstance(link, str):
                link = ""
            permalink = post.get("permalink")
            if not isinstance(permalink, str):
                permalink = ""
            if not (link.startswith("http://") or link.startswith("https://")) and permalink:
                link = "https://www.reddit.com" + permalink
            selftext = post.get("selftext")
            if not isinstance(selftext, str):
                selftext = ""
            created = post.get("created_utc")
            pub = ""
            if created not in (None, ""):
                try:
                    pub = datetime.fromtimestamp(
                        float(created), tz=timezone.utc
                    ).isoformat()
                except (TypeError, ValueError, OverflowError, OSError):
                    pub = ""
            _add_deal(
                deals, seen, title, link, selftext, pub,
                "r/buildapcsales", "Reddit", require_strong=True,
            )
        except Exception as exc:
            logger.warning("skipped malformed Reddit deal record: %s", exc)
            continue
    return len(deals) - before, None, note


def _ensure_deals_loaded():
    """Load the last persisted deal snapshot once per process."""
    global _deals_cache, _deals_load_event
    for _attempt in range(3):
        if _deals_cache.get("loaded") or _deals_cache.get("data"):
            return
        with _deals_lock:
            if _deals_cache.get("loaded") or _deals_cache.get("data"):
                return
            event = _deals_load_event
            if event is None:
                event = _deals_load_event = _threading.Event()
                loader = True
            else:
                loader = False
        if not loader:
            finished = event.wait(timeout=30)
            if not finished:
                # The loader exceeded the wait; abandon its event so this
                # request can retry the load on the next bounded attempt.
                with _deals_lock:
                    if (_deals_load_event is event
                            and not (_deals_cache.get("loaded")
                                     or _deals_cache.get("data"))):
                        _deals_load_event = None
                        event.set()
            continue
        try:
            snapshot, remote_load_failed = deal_store.load_with_status()
            if not isinstance(snapshot, dict):
                snapshot = {}
            stored = snapshot.get("deals") if isinstance(snapshot.get("deals"), list) else []
            deals = []
            for deal in stored:
                if not isinstance(deal, dict):
                    continue
                title = deal.get("title")
                if not isinstance(title, str) or not title.strip():
                    continue
                if not _safe_http_url(deal.get("link")):
                    continue
                if _is_known_non_pc_deal(title):
                    continue
                for field in ("source", "merchant", "cat"):
                    if field in deal and deal[field] is not None and not isinstance(deal[field], str):
                        deal[field] = str(deal[field])
                price, was_price, discount = _healthy_prices(
                    deal.get("price"), deal.get("was_price")
                )
                deal["price"], deal["was_price"] = price, was_price
                deal["discount_pct"] = discount
                _annotate_deal_health(deal)
                deals.append(_correct_deal_category(deal))
            deals = _dedupe_deals(deals)
            saved_at = _finite_float(snapshot.get("_saved_at"), 0.0)
            new_cache = {
                "at": saved_at,
                "data": deals,
                "loading": False,
                "sources": snapshot.get("sources") if isinstance(snapshot.get("sources"), dict) else {},
                "loaded": True,
                "remote_load_failed": remote_load_failed,
                "attempted_at": 0.0,
                "fail_count": 0,
            }
            with _deals_lock:
                _deals_cache = new_cache
            return
        finally:
            with _deals_lock:
                if _deals_load_event is event:
                    _deals_load_event = None
                event.set()


def _source_record(started, count, error=None, note=None):
    return {
        "last_attempt": datetime.now(timezone.utc).isoformat(),
        "last_success": None,
        "count": int(count or 0),
        "error": error,
        "note": note,
        "duration": round(_time.time() - started, 2),
    }


def _merge_source_state(state, previous):
    previous = previous if isinstance(previous, dict) else {}
    for name, record in state.items():
        old = previous.get(name)
        if not isinstance(old, dict):
            old = {}
        if record.get("error") is None:
            record["last_success"] = record["last_attempt"]
        else:
            record["last_success"] = old.get("last_success")
            if not record.get("count"):
                record["count"] = old.get("count", 0)
    return state


def _refresh_deals_inner():
    global _deals_cache
    _ensure_deals_loaded()
    remote_load_failed = bool(_deals_cache.get("remote_load_failed"))
    previous = list(_deals_cache.get("data") or [])
    previous_at = _deals_cache.get("at")
    previous_sources = dict(_deals_cache.get("sources") or {})
    deals = []
    seen = {}
    state = {}

    # Direct retailer pages come first so a duplicate Slickdeals repost does
    # not replace the primary listing.
    started = _time.time()
    try:
        count, error, note = _fetch_newegg_deals(deals, seen)
    except Exception as exc:
        count, error, note = 0, str(exc), None
    state["Newegg"] = _source_record(started, count, error, note)

    started = _time.time()
    try:
        count, error, note = _fetch_microcenter_deals(deals, seen)
    except Exception as exc:
        count, error, note = 0, str(exc), None
    state["Micro Center"] = _source_record(started, count, error, note)

    # Prefer retailer APIs / affiliate feeds when credentials are configured.
    api_started = _time.time()
    try:
        api_candidates, api_sources = retailer_api.fetch_all()
    except Exception as exc:
        api_candidates, api_sources = [], {"Retailer API": {
            "count": 0, "error": str(exc), "duration": 0,
        }}
    for candidate in api_candidates:
        try:
            if not isinstance(candidate, dict):
                continue
            _add_deal(
                deals, seen, candidate.get("title"), candidate.get("link"),
                candidate.get("desc"), candidate.get("pub"),
                candidate.get("source") or "Retailer API",
                candidate.get("merchant") or candidate.get("source") or "Retailer",
                price=candidate.get("price"), image=candidate.get("image"),
                was_price=candidate.get("was_price"),
            )
        except Exception as exc:
            logger.warning("skipped malformed retailer API deal: %s", exc)
    for source_name, info in api_sources.items():
        source_started = api_started - float(info.get("duration") or 0)
        state[source_name] = _source_record(
            source_started, info.get("count") or 0, info.get("error"),
        )

    started = _time.time()
    before = len(deals)
    failed_queries = []
    queries = ["cpu", "gpu", "ssd", "motherboard", "power supply", "cooler", "ram",
               "monitor", "keyboard", "mouse", "headphones", "case", "network adapter",
               "wifi", "router", "ups", "sound card", "webcam", "speakers", "external storage",
               "external drive", "thermal paste", "surge protector"]
    for query in queries:
        url = ("https://slickdeals.net/newsearch.php?src=SearchBarV2&q="
               + query.replace(" ", "+") + "&searcharea=deals&searchin=first&rss=1")
        try:
            import requests
            response = requests.get(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) pcparts-deal-finder/1.0"},
                timeout=5,
            )
            response.raise_for_status()
            root = ET.fromstring(response.content)
        except Exception:
            failed_queries.append(query)
            continue
        for item in root.findall(".//item"):
            _add_deal(
                deals, seen,
                item.findtext("title"), item.findtext("link"), item.findtext("description"),
                item.findtext("pubDate"), "Slickdeals", "Slickdeals",
            )
    slick_count = len(deals) - before
    slick_error = None
    if failed_queries:
        if slick_count:
            slick_error = f"{len(failed_queries)}/{len(queries)} queries failed"
        else:
            slick_error = f"all {len(queries)} queries failed"
    state["Slickdeals"] = _source_record(started, slick_count, slick_error)

    for source, url in EXTRA_DEAL_FEEDS:
        started = _time.time()
        try:
            count, error = _fetch_rss_deals(source, url, deals, seen)
        except Exception as exc:
            count, error = 0, str(exc)
        state[source] = _source_record(started, count, error)

    reddit_enabled = bool(
        (os.environ.get("REDDIT_CLIENT_ID") or "").strip()
        and (os.environ.get("REDDIT_CLIENT_SECRET") or "").strip()
    )
    if reddit_enabled:
        started = _time.time()
        try:
            count, error, note = _fetch_reddit_deals(deals, seen)
        except Exception as exc:
            count, error, note = 0, str(exc), None
        state["r/buildapcsales"] = _source_record(started, count, error, note)

    now = _time.time()
    now_iso = datetime.now(timezone.utc).isoformat()
    previous_by_link = {}
    for old in previous:
        if isinstance(old, dict) and old.get("link"):
            previous_by_link[_canonical_deal_key(old["link"])] = old
    for deal in deals:
        old = previous_by_link.get(_canonical_deal_key(deal.get("link", ""))) or {}
        deal["first_seen"] = old.get("first_seen") or now_iso
        deal["last_seen"] = now_iso
        price, was_price, discount = _healthy_prices(
            deal.get("price"), deal.get("was_price")
        )
        deal["price"], deal["was_price"] = price, was_price
        deal["discount_pct"] = discount
        old_price = _finite_float(old.get("price"))
        if old_price and price and old_price > 0:
            ratio = price / old_price
            if ratio > MAX_SNAPSHOT_PRICE_JUMP or ratio < (1 / MAX_SNAPSHOT_PRICE_JUMP):
                deal["price_suspect"] = True
        _annotate_deal_health(deal)

    state = _merge_source_state(state, previous_sources)
    # If every source failed, keep the last good feed rather than publishing
    # an empty page. Source health still records the failures, and the old
    # timestamp is preserved so the UI does not claim the feed is fresh.
    used_previous = False
    if not deals and previous:
        deals = previous
        used_previous = True
    deals = [_correct_deal_category(d) for d in deals]
    deals = _dedupe_deals(deals)

    cache_at = previous_at if used_previous and previous_at else now
    cache_iso = (now_iso if cache_at == now
                 else datetime.fromtimestamp(cache_at, tz=timezone.utc).isoformat())
    refresh_ok = bool(deals) and not used_previous
    previous_fail_count = int(_deals_cache.get("fail_count") or 0)
    fail_count = 0 if refresh_ok else previous_fail_count + 1
    _deals_cache = {
        "at": cache_at, "data": deals, "loading": True,
        "sources": state, "loaded": True,
        "remote_load_failed": False,
        "attempted_at": now, "fail_count": fail_count,
    }
    try:
        deal_store.save({"_saved_at": cache_at, "_saved_at_iso": cache_iso,
                         "deals": deals, "sources": state},
                        remote=(refresh_ok and bool(deals)))
    except Exception as exc:
        logger.warning("could not save deal snapshot: %s", exc)
    with _deals_lock:
        _deals_cache["loading"] = False


def _refresh_deals():
    """Run a refresh without ever leaving the loading flag stuck on failure."""
    started = _time.time()
    try:
        _refresh_deals_inner()
    except Exception as exc:
        logger.warning("deal refresh failed: %s", exc)
        with _deals_lock:
            if _finite_float(_deals_cache.get("attempted_at"), 0.0) < started:
                _deals_cache["attempted_at"] = _time.time()
                _deals_cache["fail_count"] = int(
                    _deals_cache.get("fail_count") or 0
                ) + 1
    finally:
        with _deals_lock:
            _deals_cache["loading"] = False


def fetch_deals(sort="newest", cat=None, q=None, direct=False, min_off=None):
    # Serve the persisted snapshot immediately; refresh in the background so a
    # cold start can never block the page on retailer requests.
    _ensure_deals_loaded()
    now = _time.time()
    data = _deals_cache.get("data") or []
    fail_count = int(_deals_cache.get("fail_count") or 0)
    cooldown = 0 if fail_count <= 0 else min(3600, 60 * (2 ** min(fail_count - 1, 5)))
    attempted_at = _finite_float(_deals_cache.get("attempted_at"), 0.0)
    stale = (not data) or (now - _finite_float(_deals_cache.get("at"), 0.0)) > 600
    if stale and now - attempted_at >= cooldown:
        with _deals_lock:
            if not _deals_cache.get("loading"):
                _deals_cache["loading"] = True
                _threading.Thread(target=_refresh_deals, daemon=True).start()
    healthy = []
    hidden_links = deal_reports.hidden_links()
    if hidden_links is None:
        logger.warning("moderation hidden links unavailable on cold start; suppressing deals")
        return []
    hidden_keys = {_canonical_deal_key(link) for link in hidden_links}
    for item in _deals_cache["data"]:
        if not isinstance(item, dict) or _is_known_non_pc_deal(item.get("title")):
            continue
        link = str(item.get("link") or "").strip()
        if link in hidden_links or _canonical_deal_key(link) in hidden_keys:
            continue
        item = _correct_deal_category(item)
        _annotate_deal_health(item)
        verification = deal_verify.check_for(item.get("link"))
        if verification:
            item["price_checked_at"] = verification.get("checked_at")
            item["price_check_status"] = verification.get("status")
            item["price_verified"] = verification.get("price")
            if verification.get("changed"):
                item["price_suspect"] = True
        if _deal_is_dead(item) or item.get("price_suspect"):
            continue
        healthy.append(item)
    deals = _dedupe_deals(healthy)

    def when(d):
        return _as_datetime(d.get("pubDate")) or datetime.min.replace(tzinfo=timezone.utc)

    if cat and cat not in ("", "all", None):
        deals = [d for d in deals if d.get("cat") == cat]
    query = (q or "").strip().lower()
    if query:
        terms = query.split()
        deals = [d for d in deals if all(
            term in " ".join(str(d.get(key) or "") for key in
                             ("title", "merchant", "source", "desc")).lower()
            for term in terms
        )]
    if direct:
        deals = [d for d in deals if _is_direct_deal(d)]
    min_off = _finite_float(min_off) if min_off not in (None, "") else None
    if min_off:
        deals = [d for d in deals if (d.get("discount_pct") or 0) >= min_off]

    if sort == "oldest":
        deals.sort(key=when)
    elif sort == "price_asc":
        deals.sort(key=lambda d: (d.get("price") is None, d.get("price") or 0))
    elif sort == "price_desc":
        deals.sort(key=lambda d: (d.get("price") is None, -(d.get("price") or 0)))
    elif sort == "discount":
        deals.sort(key=lambda d: (d.get("discount_pct") is None,
                                  -(d.get("discount_pct") or 0)))
    else:  # newest
        deals.sort(key=when, reverse=True)
    return deals[:240]


@app.route("/deals.rss")
def deals_rss():
    deals_data = fetch_deals("newest")[:60]
    base = _page_origin()
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0"><channel>',
        '<title>PC Parts Deal Finder - PC hardware deals</title>',
        f'<link>{xml_escape(base + "/deals")}</link>',
        '<description>Recent PC hardware deals, filtered to PC parts and prebuilts.</description>',
        f'<language>en-us</language>',
    ]
    for deal in deals_data:
        title = xml_escape(deal.get("title") or "")
        link = xml_escape(deal.get("link") or "")
        desc = xml_escape(deal.get("desc") or "")
        pub = _as_datetime(deal.get("pubDate"))
        item = [f"<item><title>{title}</title><link>{link}</link>",
                f"<guid isPermaLink=\"true\">{link}</guid>",
                f"<description>{desc}</description>"]
        if deal.get("price") is not None:
            item.append(f"<category>{xml_escape((CATS.get(deal.get('cat')) or {}).get('title', 'PC deal'))}</category>")
        if pub:
            item.append(f"<pubDate>{format_datetime(pub)}</pubDate>")
        item.append("</item>")
        parts.append("".join(item))
    parts.append("</channel></rss>")
    return Response("".join(parts), mimetype="application/rss+xml",
                    headers={"Cache-Control": "public, max-age=300"})


@app.route("/deals")
def deals():
    sort = request.args.get("sort", "newest")
    cat = request.args.get("cat", "all")
    q = (request.args.get("q") or "").strip()
    direct = request.args.get("direct") == "1"
    show_stale = request.args.get("stale") == "1"
    min_off = _finite_float(request.args.get("min_off") or 0, 0.0)
    if min_off is None or min_off < 0 or min_off > 100:
        min_off = 0
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError, OverflowError):
        page = 1
    per_page = 24
    all_deals = fetch_deals(sort, cat, q=q, direct=direct, min_off=min_off or None)
    hidden_stale = 0
    if not show_stale:
        kept = []
        for deal in all_deals:
            age = _age_days(deal.get("pubDate") or deal.get("first_seen"))
            if age is not None and age >= HIDE_STALE_DEAL_DAYS:
                hidden_stale += 1
                continue
            kept.append(deal)
        all_deals = kept
    total = len(all_deals)
    if q and total == 0:
        analytics.track_async("deal_search_miss", q[:80])
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    deals_age = _time.time() - float(_deals_cache.get("at") or 0)
    part_index = _deal_part_index("us")
    page_deals = []
    for deal in all_deals[(page - 1) * per_page:page * per_page]:
        item = dict(deal)
        item["part"] = _match_deal_part(deal, part_index)
        if item["part"] and item.get("price") is not None:
            item["signal"] = _price_signal(
                item["part"]["cat"], item["part"].get("name") or "",
                item["price"], "us",
            )
        age = _age_days(deal.get("pubDate") or deal.get("first_seen"))
        item["age_days"] = age
        item["stale"] = age is not None and age >= STALE_DEAL_DAYS
        page_deals.append(item)
    deals_loading = bool(_deals_cache.get("loading"))
    response = make_response(render_template(
        "deals.html", deals=page_deals,
        sort=sort, cat=cat, cats=CATS, page=page, pages=pages, total=total,
        per_page=per_page, deals_updated=_deals_cache.get("at"),
        deals_loading=deals_loading,
        deals_stale=bool(_deals_cache.get("at")) and deals_age > 6 * 3600,
        stale_days=STALE_DEAL_DAYS,
        hide_stale_days=HIDE_STALE_DEAL_DAYS,
        show_stale=show_stale, hidden_stale=hidden_stale,
        sponsored_deal=monetization.sponsored_deal(),
        q=q, direct=direct, min_off=min_off,
    ))
    if deals_loading:
        response.headers["Cache-Control"] = "no-store"
    return response


REPORT_REASONS = {"expired", "wrong_price", "not_pc", "other"}


@app.route("/api/deals/report", methods=["POST"])
def api_deal_report():
    retry = _rate_limited("deal_report", 10)
    if retry:
        return _rate_response(retry)
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "invalid request"}), 400
    link = _safe_http_url(str(data.get("link") or "")[:2000])
    title = " ".join(str(data.get("title") or "").split())[:300]
    reason = str(data.get("reason") or "other")[:40]
    details = " ".join(str(data.get("details") or "").split())[:500]
    source = " ".join(str(data.get("source") or "").split())[:100]
    if not link or not title or reason not in REPORT_REASONS:
        return jsonify({"ok": False, "error": "invalid report"}), 400
    result = deal_reports.add({
        "link": link,
        "title": title,
        "source": source,
        "reason": reason,
        "details": details,
    })
    if result == "unavailable":
        return jsonify({"ok": False, "error": "report store is unavailable"}), 503
    if result == "duplicate":
        return jsonify({
            "ok": True,
            "message": "This deal was already reported — thanks.",
        })
    logger.warning("deal report %s: %s | %s", reason, link, title[:120])
    return jsonify({"ok": True, "message": "Thanks — we will review this deal."})


@app.route("/api/deal-prices/check", methods=["POST"])
def api_deal_prices_check():
    if not _deal_link_authorised():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    if not _BATCH_JOB_SLOTS.acquire(blocking=False):
        return jsonify({"ok": False, "error": "batch job already running"}), 503
    try:
        _ensure_deals_loaded()
        limit = request.args.get("limit", 20)
        try:
            limit = max(1, min(100, int(limit)))
        except (TypeError, ValueError):
            limit = 20
        result = deal_verify.check_deals(_deals_cache.get("data") or [], limit=limit)
    finally:
        _BATCH_JOB_SLOTS.release()
    ok = not result.get("error")
    return jsonify({"ok": ok, **result}), (200 if ok else 503)


@app.route("/api/deal-reports")
def api_deal_reports():
    if not _deal_link_authorised():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    return jsonify({"reports": deal_reports.recent(request.args.get("limit", 50))})


def _moderation_authorised():
    username = os.environ.get("MODERATION_USER") or ""
    password = os.environ.get("MODERATION_PASSWORD") or ""
    if not (username and password):
        return False
    auth = request.authorization
    return bool(
        auth
        and _token_equal(auth.username, username)
        and _token_equal(auth.password, password)
    )


_ADMIN_HEADERS = {
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex",
}


_ADMIN_CSRF_SECRET = secrets.token_bytes(32)


def _admin_csrf_token():
    username = os.environ.get("MODERATION_USER") or ""
    return hmac.new(
        _ADMIN_CSRF_SECRET, username.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _admin_csrf_valid():
    supplied = request.form.get("csrf_token") or ""
    expected = _admin_csrf_token()
    return _token_equal(supplied, expected)


@app.route("/admin/deal-reports", methods=["GET", "POST"])
def admin_deal_reports():
    retry = _rate_limited("admin_reports", 60)
    if retry:
        return ("Too many requests. Try again shortly.", 429,
                {**_ADMIN_HEADERS, "Retry-After": str(retry)})
    if not _moderation_authorised():
        return Response(
            "Authentication required", 401,
            {**_ADMIN_HEADERS, "WWW-Authenticate": 'Basic realm="moderation"'},
        )
    if request.method == "POST":
        if not _admin_csrf_valid():
            return Response("Invalid CSRF token", status=403, headers=_ADMIN_HEADERS)
        action = request.form.get("action") or ""
        if action == "resolve":
            deal_reports.resolve(request.form.get("id") or "")
        elif action == "hide":
            deal_reports.hide_link(request.form.get("link") or "")
        elif action == "unhide":
            deal_reports.unhide_link(request.form.get("link") or "")
        elif action == "filter":
            deal_reports.add_filter(request.form.get("word") or "")
        elif action == "remove_filter":
            deal_reports.remove_filter(request.form.get("word") or "")
        response = redirect(_regional_location(url_for("admin_deal_reports")))
        for name, value in _ADMIN_HEADERS.items():
            response.headers[name] = value
        return response
    hidden = deal_reports.hidden_links()
    filters = deal_reports.custom_filters()
    return render_template(
        "admin_reports.html", cats=CATS,
        reports=deal_reports.recent(100),
        hidden=sorted(hidden or []),
        filters=filters or [],
        csrf_token=_admin_csrf_token(),
    ), 200, _ADMIN_HEADERS

@app.route("/api/deal-links/check", methods=["POST"])
def api_deal_links_check():
    if not _deal_link_authorised():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    _ensure_deals_loaded()
    with _deal_health_lock:
        if _deal_health.get("running"):
            return jsonify({"ok": True, "running": True, "message": "already running"}), 202
    _threading.Thread(target=_run_deal_health_check, daemon=True).start()
    return jsonify({"ok": True, "started": True, "limit": 40}), 202


@app.route("/api/deal-links/status")
def api_deal_links_status():
    if not _deal_link_authorised():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    with _deal_health_lock:
        summary = dict(_deal_health.get("summary") or {})
        summary.update({
            "running": bool(_deal_health.get("running")),
            "checked_at": _deal_health.get("checked_at"),
            "stored": len(_deal_health.get("entries") or {}),
        })
    return jsonify({"ok": True, **summary})


@app.route("/privacy")
def privacy():
    return render_template("privacy.html", cats=CATS)


@app.route("/methodology")
def methodology():
    return render_template("methodology.html", cats=CATS)


@app.route("/about")
def about():
    return render_template("about.html", cats=CATS)


@app.route("/contact")
def contact():
    return render_template("contact.html", cats=CATS)

@app.route("/ads.txt")
def ads_txt():
    pub = (os.environ.get("ADSENSE_CLIENT") or "ca-pub-2012616805883507").replace(
        "ca-pub-", "pub-"
    )
    body = f"google.com, {pub}, DIRECT, f08c47fec0942fa0\n"
    return Response(body, mimetype="text/plain")

@app.route("/compat")
def compat():
    return render_template("compat.html", cats=CATS)

@app.route("/watchlist")
def watchlist():
    return render_template("watchlist.html", cats=CATS)

def _part_spec(cat, r):
    """Short human-readable specs for leaderboard rows."""
    def add(v):
        if v not in (None, "", 0):
            bits.append(str(v))
    bits = []
    name = r.get("name") or ""
    if cat == "cpu":
        m = _re.search(r"Ryzen [3579] (\d)(\d{3})", name, _re.I)
        if m:
            add("Ryzen " + m.group(1) + "000")
        else:
            m = _re.search(r"Core (?:Ultra )?[579] (\d{3})", name, _re.I)
            if m:
                add("Core Ultra " + m.group(1)[0] + "00")
            else:
                m = _re.search(r"Core i[3579]-(\d{4,5})", name, _re.I)
                if m:
                    d = m.group(1)
                    add((d[:2] if len(d) == 5 else d[0]) + "th gen")
        add(r.get("socket"))
        if r.get("cores"):
            add(str(r["cores"]) + "C/" + str(r.get("threads") or "?") + "T")
        if r.get("tdp"):
            add(str(r["tdp"]) + "W")
    elif cat == "gpu":
        m = _re.search(r"(RTX|GTX)\s*(\d{2})\d{2}", name, _re.I)
        if m:
            add(m.group(1).upper() + " " + m.group(2) + " series")
        m = _re.search(r"RX\s*(\d)\d{3}", name, _re.I)
        if m:
            add("RX " + m.group(1) + "000 series")
        m = _re.search(r"Arc\s*([AB])\d{3}", name, _re.I)
        if m:
            add("Arc " + m.group(1).upper() + " series")
        if r.get("vram_gb"):
            add(str(r["vram_gb"]) + "GB VRAM")
        if r.get("length"):
            add(str(r["length"]) + "mm")
    elif cat == "motherboard":
        add(r.get("socket"))
        add(board_ram_type(r))
        add(r.get("form_factor"))
        if r.get("ram_slots"):
            add(str(r["ram_slots"]) + " slots")
        if r.get("max_ram_gb"):
            add("max " + str(r["max_ram_gb"]) + "GB")
    elif cat == "memory":
        add(r.get("module_type"))
        if r.get("capacity_gb"):
            add(str(r["capacity_gb"]) + "GB")
        if r.get("speed_ghz"):
            add(str(r["speed_ghz"]) + "GHz")
        if r.get("cas_timing"):
            add("CL" + str(r["cas_timing"]))
    elif cat == "storage":
        add(r.get("storage_type"))
        if r.get("capacity_gb"):
            add(str(r["capacity_gb"]) + "GB")
        add(r.get("interface"))
    elif cat == "psu":
        if r.get("wattage"):
            add(str(r["wattage"]) + "W")
        add(r.get("efficiency"))
        add(r.get("modular"))
    elif cat == "case":
        add(r.get("form_factor"))
        add(r.get("color"))
    elif cat == "cooler":
        if r.get("radiator_size"):
            add(str(r["radiator_size"]) + "mm")
        if r.get("decibels"):
            add(str(r["decibels"]) + "dB")
    elif cat == "monitor":
        if r.get("size"):
            add(str(r["size"]) + '"')
        add(r.get("resolution"))
        if r.get("refresh_rate"):
            add(str(r["refresh_rate"]) + "Hz")
        add(r.get("panel_type"))
    elif cat == "keyboard":
        add(r.get("style"))
        add(r.get("switches"))
        add(r.get("connection"))
    elif cat == "mouse":
        add(r.get("tracking"))
        add(r.get("connection"))
        if r.get("max_dpi"):
            add(str(r["max_dpi"]) + " DPI")
    elif cat == "headphones":
        add(r.get("form_factor"))
        add("Wireless" if r.get("is_wireless") else "Wired")
    elif cat == "network":
        add(r.get("protocol"))
        add(r.get("interface"))
    elif cat == "router":
        add(r.get("wireless_standard"))
        add(r.get("bands"))
        add(r.get("speed"))
        add(r.get("ports"))
    elif cat == "ups":
        if r.get("capacity_va"):
            add(str(r["capacity_va"]) + "VA")
        if r.get("capacity_w"):
            add(str(r["capacity_w"]) + "W")
    elif cat == "sound":
        add(r.get("channels"))
        add(r.get("snr"))
        add(r.get("sample_rate"))
        add(r.get("interface"))
    elif cat == "webcam":
        add(r.get("resolution"))
        add(r.get("connection"))
    elif cat == "speakers":
        add(r.get("configuration"))
        add(r.get("total_wattage"))
        add(r.get("frequency_response"))
    elif cat == "external_storage":
        add(r.get("type"))
        add(r.get("interface"))
        if r.get("capacity_gb"):
            add(str(r["capacity_gb"]) + "GB")
    elif cat == "surge_protector":
        if r.get("outlets"):
            add(str(r["outlets"]) + " outlets")
        if r.get("joule_rating"):
            add(str(r["joule_rating"]) + "J")
    elif cat == "thermal_paste":
        add(r.get("brand"))
    return " · ".join(bits) if bits else "—"


PART_SPEC_FIELDS = {
    "cpu": [("mark", "CPU Mark"), ("rank", "PassMark rank"), ("cores", "Cores"),
            ("threads", "Threads"), ("socket", "Socket"), ("tdp", "TDP (W)"),
            ("value", "Value (mark/$)")],
    "gpu": [("score", "G3D Mark"), ("vram_gb", "VRAM (GB)"), ("length", "Length (mm)"),
            ("value", "Value (score/$)")],
    "memory": [("module_type", "Type"), ("speed_ghz", "Speed (GHz)"),
               ("capacity_gb", "Capacity (GB)"), ("modules", "Modules"),
               ("module_size_gb", "Module size (GB)"), ("cas_timing", "CAS latency"),
               ("error_correction", "Error correction"), ("color", "Colour"),
               ("price_per_gb", "$/GB")],
    "storage": [("storage_type", "Type"), ("capacity_gb", "Capacity (GB)"),
                ("form_factor", "Form factor"), ("interface", "Interface"),
                ("price_per_gb", "$/GB")],
    "psu": [("wattage", "Wattage"), ("efficiency", "80+ rating"), ("modular", "Modular"),
            ("form_factor", "Form factor"), ("price_per_watt", "$/W")],
    "motherboard": [("socket", "Socket"), ("form_factor", "Form factor"),
                    ("max_ram_gb", "Max RAM (GB)"), ("ram_slots", "RAM slots"),
                    ("value", "Value (1/$)")],
    "case": [("form_factor", "Form factor"), ("color", "Colour"),
             ("psu_wattage", "PSU max (W)"), ("side_panel", "Side panel"),
             ("internal_bays", "Internal bays"), ("external_bays", "External bays")],
    "cooler": [("radiator_size", "Radiator (mm)"), ("decibels", "Noise (dB)"),
               ("fan_rpm", "Fan RPM"), ("color", "Colour")],
    "monitor": [("size", "Size (in)"), ("resolution", "Resolution"),
                ("refresh_rate", "Refresh (Hz)"), ("response_time", "Response (ms)"),
                ("panel_type", "Panel"), ("aspect_ratio", "Aspect ratio")],
    "keyboard": [("style", "Style"), ("switches", "Switches"), ("backlight", "Backlight"),
                 ("tenkeyless", "Tenkeyless"), ("connection", "Connection"), ("color", "Colour")],
    "mouse": [("tracking", "Tracking"), ("connection", "Connection"), ("max_dpi", "Max DPI"),
              ("hand_orientation", "Hand orientation"), ("color", "Colour")],
    "headphones": [("form_factor", "Form factor"), ("type", "Type"),
                   ("is_wireless", "Wireless"), ("has_microphone", "Microphone"),
                   ("frequency_response", "Frequency response"), ("color", "Colour")],
    "network": [("protocol", "Protocol"), ("interface", "Interface")],
    "ups": [("capacity_w", "Capacity (W)"), ("capacity_va", "Capacity (VA)")],
    "sound": [("channels", "Channels"), ("snr", "SNR (dB)"), ("sample_rate", "Sample rate"),
              ("chipset", "Chipset"), ("interface", "Interface"), ("digital_audio", "Digital audio")],
    "webcam": [("resolution", "Resolution"), ("connection", "Connection"),
               ("focus_type", "Focus"), ("fov", "Field of view")],
    "speakers": [("configuration", "Configuration"), ("total_wattage", "Total watts"),
                 ("frequency_response", "Frequency response"), ("color", "Colour")],
    "external_storage": [("type", "Type"), ("interface", "Interface"),
                         ("capacity_gb", "Capacity (GB)"), ("price_per_gb", "$/GB"),
                         ("color", "Colour")],
    "router": [("wireless_standard", "Wi-Fi standard"), ("bands", "Bands"),
               ("speed", "Speed"), ("ports", "Ports")],
    "surge_protector": [("outlets", "Outlets"), ("joule_rating", "Joules")],
}

PART_VARIANT_FIELDS = {
    "cpu": ("cores", "threads", "socket", "tdp"),
    "gpu": ("vram_gb", "length", "price_source"),
    "memory": ("module_type", "speed_ghz", "capacity_gb", "modules", "cas_timing", "color"),
    "storage": ("storage_type", "capacity_gb", "interface", "form_factor"),
    "psu": ("wattage", "efficiency", "modular", "form_factor"),
    "case": ("form_factor", "color", "side_panel", "psu_wattage"),
    "cooler": ("radiator_size", "decibels", "fan_rpm", "color"),
    "monitor": ("size", "resolution", "refresh_rate", "panel_type", "response_time"),
    "keyboard": ("style", "switches", "connection", "color", "tenkeyless"),
    "mouse": ("tracking", "connection", "max_dpi", "color"),
    "headphones": ("form_factor", "is_wireless", "type", "color"),
    "network": ("protocol", "interface"),
    "ups": ("capacity_w", "capacity_va"),
    "sound": ("channels", "snr", "sample_rate", "interface"),
    "webcam": ("resolution", "connection", "focus_type", "fov"),
    "speakers": ("configuration", "total_wattage", "frequency_response", "color"),
    "external_storage": ("type", "interface", "capacity_gb", "color"),
    "router": ("wireless_standard", "bands", "speed", "ports"),
    "surge_protector": ("outlets", "joule_rating"),
    "thermal_paste": ("model",),
    "prebuilt": ("model",),
}


def _hashable(value):
    if isinstance(value, dict):
        return tuple(sorted((k, _hashable(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_hashable(v) for v in value)
    return value


def _part_variants(cat, rows):
    """Collapse duplicate listing rows into distinct product variants."""
    fields = PART_VARIANT_FIELDS.get(cat, ("model",))
    groups = {}
    for row in rows:
        key = tuple(_hashable(row.get(f)) for f in fields)
        current = groups.get(key)
        if current is None:
            groups[key] = row
            continue
        price, old_price = row.get("price"), current.get("price")
        if price is not None and (old_price is None or price < old_price):
            groups[key] = row
    return sorted(groups.values(), key=lambda r: (r.get("price") is None, r.get("price") or 0, r.get("name") or ""))


def _fmt_spec(value):
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, float)):
        if abs(value - round(value)) < 1e-9:
            return f"{int(round(value)):,}"
        return f"{value:,.2f}".rstrip("0").rstrip(".")
    if isinstance(value, dict):
        for key in ("default", "max", "min"):
            if key in value:
                return _fmt_spec(value[key])
        return ", ".join(f"{key}: {_fmt_spec(item)}" for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return ", ".join(_fmt_spec(v) for v in value)
    return str(value)


def _part_specs(cat, row):
    out = []
    for field, label in PART_SPEC_FIELDS.get(cat, []):
        value = row.get(field)
        if value in (None, "", [], {}):
            continue
        out.append((label, _fmt_spec(value)))
    return out


def _part_alternatives(cat, row, rows, limit=6):
    price = row.get("price")
    candidates = [
        r for r in rows
        if r.get("name") and r.get("name") != row.get("name")
        and is_eligible(cat, r) and r.get("price") and r.get("value")
    ]
    quality = {"storage": is_current_storage, "psu": is_current_psu, "memory": is_consumer_memory}.get(cat)
    if quality:
        preferred = [r for r in candidates if quality(r)]
        if len(preferred) >= 3:
            candidates = preferred
    if not candidates:
        candidates = [
            r for r in rows
            if r.get("name") and r.get("name") != row.get("name")
            and r.get("price") and r.get("value")
        ]
    if price:
        low, high = price * 0.55, price * 1.85
        within = [r for r in candidates if low <= (r.get("price") or 0) <= high]
        if len(within) >= 3:
            candidates = within
    if cat in ("cpu", "motherboard") and row.get("socket"):
        same = [r for r in candidates if r.get("socket") == row.get("socket")]
        if len(same) >= 3:
            candidates = same
    elif cat == "memory" and row.get("module_type"):
        same = [r for r in candidates if r.get("module_type") == row.get("module_type")]
        if len(same) >= 3:
            candidates = same
    elif cat == "storage" and row.get("storage_type"):
        same = [r for r in candidates if r.get("storage_type") == row.get("storage_type")]
        if same:
            candidates = same
    elif cat == "psu" and row.get("wattage"):
        low, high = row["wattage"] * 0.65, row["wattage"] * 1.55
        same = [r for r in candidates if r.get("wattage") and low <= r["wattage"] <= high]
        if len(same) >= 3:
            candidates = same
    elif cat == "case" and row.get("form_factor"):
        same = [r for r in candidates if r.get("form_factor") == row.get("form_factor")]
        if len(same) >= 3:
            candidates = same
    candidates.sort(key=lambda r: r.get("value") or 0, reverse=True)
    return [
        {
            "name": r.get("name"),
            "slug": part_slug(r.get("name") or ""),
            "price": r.get("price"),
            "value": r.get("value"),
            "spec": _part_spec(cat, r),
        }
        for r in candidates[:limit]
    ]


def _trim_history_outliers(points):
    """Drop clearly implausible price snapshots before computing a low.

    A single bad import can otherwise make a normal deal look hundreds of
    percent above its "90-day low" and mislead the buy/wait badge.
    """
    if len(points) < 3:
        return points
    prices = [p.get("price") for p in points
              if isinstance(p, dict) and isinstance(p.get("price"), (int, float))
              and math.isfinite(p["price"])]
    if not prices:
        return points
    median = statistics.median(prices)
    if median <= 0:
        return points
    low = median * HISTORY_LOW_OUTLIER_RATIO
    high = median * HISTORY_HIGH_OUTLIER_RATIO
    kept = [
        p for p in points
        if isinstance(p, dict) and isinstance(p.get("price"), (int, float))
        and math.isfinite(p["price"]) and low <= p["price"] <= high
    ]
    return kept or points


def _part_history_stats(history):
    points = []
    for item in history or []:
        if not isinstance(item, dict):
            continue
        try:
            price = float(item.get("price"))
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(price):
            continue
        try:
            ts = float(item.get("ts"))
        except (TypeError, ValueError, OverflowError):
            ts = None
        if ts is not None and not math.isfinite(ts):
            ts = None
        points.append({"ts": ts, "price": price})
    points.sort(key=lambda item: item.get("ts") or 0)
    points = _trim_history_outliers(points)
    prices = [p["price"] for p in points]
    cutoff = _time.time() - 90 * 86400
    recent = [p["price"] for p in points if (p.get("ts") or 0) >= cutoff]
    return {
        "points": points,
        "count": len(points),
        "lowest": min(prices) if prices else None,
        "highest": max(prices) if prices else None,
        "low90": min(recent) if recent else None,
        "latest": points[-1]["price"] if points else None,
    }


def _row_price_history(cat, row, region):
    name = row.get("name") or ""
    variant = part_variant_key(cat, row)
    if variant and variant != name:
        try:
            return get_price_history(cat, name, region, variant=variant)
        except TypeError:
            pass
    return get_price_history(cat, name, region)


def _price_signal(cat, name, current_price, region="us", variant=None):
    """Small buy/wait hint based on the recorded 90-day low."""
    try:
        current = float(current_price)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(current) or current <= 0:
        return None
    if variant and variant != name:
        try:
            history = get_price_history(cat, name, region, variant=variant)
        except TypeError:
            history = get_price_history(cat, name, region)
    else:
        history = get_price_history(cat, name, region)
    stats = _part_history_stats(history)
    low = stats.get("low90")
    if not low or low <= 0:
        return None
    pct = round((current - low) / low * 100, 1)
    if pct <= 2:
        label, tone = "Near 90-day low", "success"
    elif pct <= 8:
        label, tone = "Good price", "info"
    elif pct >= 20:
        label, tone = "Above 90-day low", "warning"
    else:
        label, tone = "Typical price", "secondary"
    return {"percent": pct, "label": label, "tone": tone, "low": low}


def _part_json_ld(cat, meta, row, variants, alternatives, specs, region, url, image_url=None):
    name = row.get("name") or "PC part"
    prices = [v.get("price") for v in variants if v.get("price") is not None]
    description = (
        f"{name} specs, benchmark score, value ranking and price history. "
        f"Estimated prices from public benchmark and retailer data."
    )
    product = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": name,
        "category": meta["title"],
        "url": url,
        "description": description,
        "additionalProperty": [
            {"@type": "PropertyValue", "name": label, "value": value}
            for label, value in specs
        ],
    }
    if row.get("brand"):
        product["brand"] = {"@type": "Brand", "name": row["brand"]}
    if image_url:
        product["image"] = image_url
    if prices:
        product["offers"] = {
            "@type": "AggregateOffer",
            "priceCurrency": REGION_CURRENCY.get(region, "USD"),
            "lowPrice": min(prices),
            "highPrice": max(prices),
            "offerCount": len(prices),
            "url": url,
        }
    breadcrumbs = {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Home",
             "item": url.split("/part/")[0] + "/"},
            {"@type": "ListItem", "position": 2, "name": meta["title"],
             "item": url.split("/part/")[0] + "/category/" + cat},
            {"@type": "ListItem", "position": 3, "name": name, "item": url},
        ],
    }
    data = [product, breadcrumbs]
    if alternatives:
        data.append({
            "@context": "https://schema.org",
            "@type": "ItemList",
            "name": f"Alternatives to {name}",
            "itemListElement": [
                {"@type": "ListItem", "position": i + 1, "name": alt["name"],
                 "url": url.split("/part/")[0] + f"/part/{cat}/{alt['slug']}"}
                for i, alt in enumerate(alternatives)
            ],
        })
    return data


def _find_part_matches(cache, cat, slug):
    meta = CATS.get(cat)
    if not meta or not cache:
        return []
    rows = cache.get(meta["key"], [])
    return [r for r in rows if isinstance(r, dict) and r.get("name") and part_slug(r["name"]) == slug]


_OG_CACHE = {}


@app.route("/api/og/site.png")
def site_og_image():
    """1200x630 social preview used by pages without a specific photo."""
    retry = _rate_limited("api_og", 120)
    if retry:
        return _rate_response(retry)
    site_host = urlsplit(_page_origin()).hostname or "pc-parts-an-deals.foo"
    key = ("site", site_host)
    png = _OG_CACHE.get(key)
    if png is None:
        png = og_render.render(
            "PC Parts Deal Finder", "Compare PC parts by value",
            None, "$", site_host,
        )
        if len(_OG_CACHE) > 256:
            _OG_CACHE.clear()
        _OG_CACHE[key] = png
    return Response(png, mimetype="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.route("/api/og/<cat>/<slug>.png")
def part_og_image(cat, slug):
    """Guaranteed 1200x630 PNG social preview for a part page."""
    retry = _rate_limited("api_og", 120)
    if retry:
        return _rate_response(retry)
    if cat not in CATS:
        abort(404)
    matches = _find_part_matches(get_data(region=_region()), cat, slug)
    if not matches:
        abort(404)
    variants = _part_variants(cat, matches)
    main = variants[0] if variants else matches[0]
    name = main.get("name") or "PC part"
    region = _region()
    cache = get_data(region=region) or {}
    price = main.get("price")
    symbol = cache.get("_currency_symbol", "$")
    site_host = urlsplit(_page_origin()).hostname or "pc-parts-an-deals.foo"
    key = (cat, slug, round(float(price), 2) if price is not None else None,
           region, site_host)
    png = _OG_CACHE.get(key)
    if png is None:
        png = og_render.render(name, CATS[cat]["title"], price, symbol, site_host)
        if len(_OG_CACHE) > 256:
            _OG_CACHE.clear()
        _OG_CACHE[key] = png
    return Response(png, mimetype="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.route("/part/<cat>/<slug>")
def part_page(cat, slug):
    if cat not in CATS:
        abort(404)
    matches = _find_part_matches(get_data(region=_region()), cat, slug)
    if not matches:
        abort(404)
    variant_rows = _part_variants(cat, matches)
    variant_total = len(variant_rows)
    region = _region()
    retailers = []
    variants = []
    for variant in variant_rows[:25]:
        name = variant.get("name") or ""
        exact = _exact_retailer_url(variant, region)
        variants.append(dict(
            variant,
            _spec=_part_spec(cat, variant),
            buy_url=_signed_go_path(exact, cat, variant.get("price")) if exact else None,
            buy_label=_retailer_label(variant) if exact else "",
        ))
    main = variants[0] if variants else dict(matches[0])
    name = main.get("name") or ""
    indexable = _part_is_indexable(cat, name, region)
    cache = get_data(region=region) or {}
    symbol = cache.get("_currency_symbol", "$")
    q = quote(name + BUY_SUFFIX.get(cat, ""), safe="")
    for retailer in RETAILERS.get(region, RETAILERS["us"]):
        retailers.append({
            "name": retailer["name"],
            "url": retailer["url"].replace("{q}", q),
            "cls": retailer["cls"],
        })
    exact_url = _exact_retailer_url(main, region)
    exact_label = _retailer_label(main) if exact_url else None
    image_params = {"q": name, "cat": cat}
    if exact_url:
        image_params["link"] = exact_url
        exact_url = _signed_go_path(exact_url, cat, main.get("price"))
    proxy_image = _page_origin() + url_for("api_image", **image_params)
    verified_image = verified_image_url(name)
    verified_absolute = None
    if verified_image:
        verified_absolute = (_page_origin() + verified_image
                             if verified_image.startswith("/") else verified_image)
    image_info = verified_image_info(name)
    if image_info:
        part_image = image_info["src"]
        part_srcset = image_info.get("srcset")
    else:
        part_image = proxy_image
        part_srcset = None
    og_image_url = verified_absolute or (
        _page_origin() + _region_path(region)
        + url_for("part_og_image", cat=cat, slug=slug)
    )
    history = _row_price_history(cat, main, region)
    stats = _part_history_stats(history)
    specs = _part_specs(cat, main)
    alternatives = _part_alternatives(cat, main, cache.get(CATS[cat]["key"], []))
    price_change = main.get("price_change_pct")
    if price_change is not None and abs(price_change) > 50:
        price_change = None
    price_age_days = _age_days(main.get("price_updated"))
    price_stale = (
        price_age_days is not None
        and price_age_days >= STALE_PART_PRICE_DAYS
    )
    price_signal = _price_signal(
        cat, name, main.get("price"), region,
        variant=part_variant_key(cat, main),
    )
    build_url = None
    if cat in PART_BUILD_CATS:
        build_url = "/build?" + urlencode({cat: name})
    url = _region_url(url_for("part_page", cat=cat, slug=slug))
    meta_description = (
        f"{name} specs, benchmark score, estimated price and value ranking. "
        f"Compare alternatives and retailer links."
    )
    return render_template(
        "part.html",
        cats=CATS,
        cat=cat,
        meta=CATS[cat],
        slug=slug,
        row=main,
        variants=variants,
        variant_total=variant_total,
        history=history,
        history_stats=stats,
        specs=specs,
        alternatives=alternatives,
        retailers=retailers,
        exact_url=exact_url,
        exact_label=exact_label,
        build_url=build_url,
        price_change_pct=price_change,
        price_stale=price_stale,
        price_age_days=price_age_days,
        price_signal=price_signal,
        stale_part_days=STALE_PART_PRICE_DAYS,
        eligible=is_eligible(cat, main),
        data_saved_ts=cache.get("_saved_at"),
        part_image=part_image,
        part_srcset=part_srcset,
        og_image=og_image_url,
        meta_description=meta_description,
        og_title=f"{name} - Price, Specs & Value",
        og_description=meta_description,
        canonical_url=url,
        hreflang_links=_part_hreflang(cat, slug) if indexable else [],
        region_noindex=not indexable,
        json_ld=_part_json_ld(cat, CATS[cat], main, variants, alternatives, specs, region, url, og_image_url),
        currency_code=REGION_CURRENCY.get(region, "USD"),
        symbol=symbol,
    )


BEST_UNDER_BUDGETS = {
    "cpu": (300, 500, 750, 1000, 1500, 2000),
    "gpu": (300, 500, 750, 1000, 1500, 2000),
    "prebuilt": (500, 750, 1000, 1500, 2000, 3000),
}
DEFAULT_BEST_BUDGETS = (200, 300, 500, 750, 1000)
BEST_UNDER_LIMIT = 12


@app.route("/best/<cat>/under/<int:budget>")
def best_under(cat, budget):
    if cat not in CATS or budget < 50 or budget > 10000:
        abort(404)
    region = _region()
    extra = LEADERBOARD_EXTRAS.get(cat)
    rows = [
        row for row in _rows(cat)
        if isinstance(row, dict)
        and row.get("price") is not None
        and row["price"] <= budget
        and is_eligible(cat, row)
        and (extra is None or extra(row))
    ]
    rows.sort(key=lambda row: row.get("value") or 0, reverse=True)
    items = []
    for row in rows[:BEST_UNDER_LIMIT]:
        exact = _exact_retailer_url(row, region)
        items.append({
            "row": row,
            "spec": _part_spec(cat, row),
            "url": url_for("part_page", cat=cat, slug=part_slug(row.get("name") or "")),
            "buy_url": _signed_go_path(exact, cat, row.get("price")) if exact else None,
            "signal": _price_signal(
                cat, row.get("name") or "", row.get("price"), region,
                variant=part_variant_key(cat, row),
            ),
        })
    options = BEST_UNDER_BUDGETS.get(cat, DEFAULT_BEST_BUDGETS)
    symbol = CURRENCY_SYMBOL.get(
        REGION_CURRENCY.get(region, "USD"), "$"
    )
    url = _region_url(url_for("best_under", cat=cat, budget=budget))
    meta_description = (
        f"Best value {CATS[cat]['title'].lower()} under {symbol}{budget}, "
        f"ranked by benchmark score per dollar using current estimates."
    )
    return render_template(
        "best_under.html",
        cats=CATS,
        cat=cat,
        meta=CATS[cat],
        budget=budget,
        items=items,
        budget_options=options,
        region=region,
        currency_symbol=symbol,
        canonical_url=url,
        meta_description=meta_description,
        og_title=f"Best {CATS[cat]['title']} under {symbol}{budget}",
        og_description=meta_description,
    )


@app.route("/price-history/<cat>/<slug>")
def price_history_page(cat, slug):
    if cat not in CATS:
        abort(404)
    cache = get_data(region=_region()) or {}
    matches = _find_part_matches(cache, cat, slug)
    if not matches:
        abort(404)
    variants = _part_variants(cat, matches)
    row = variants[0] if variants else matches[0]
    region = _region()
    history = _row_price_history(cat, row, region)
    stats = _part_history_stats(history)
    url = _region_url(url_for("price_history_page", cat=cat, slug=slug))
    meta_description = (
        f"{row.get('name')} price history, 90-day low and recorded price changes."
    )
    noindex = stats.get("count", 0) < 2
    return render_template(
        "price_history.html", cats=CATS, cat=cat, meta=CATS[cat],
        row=row, history_stats=stats, canonical_url=url,
        meta_description=meta_description,
        og_title=f"{row.get('name')} price history",
        og_description=meta_description,
        region_noindex=noindex,
        hreflang_links=[] if noindex else _hreflang_links(),
        price_signal=_price_signal(
            cat, row.get("name") or "", row.get("price"), region,
            variant=part_variant_key(cat, row),
        ),
    )


def _primary_row_for_slug(cache, cat, slug):
    matches = _find_part_matches(cache, cat, slug)
    if not matches:
        return None
    variants = _part_variants(cat, matches)
    return variants[0] if variants else matches[0]


@app.route("/compare/<cat>/<slug1>/vs/<slug2>")
def compare_parts_page(cat, slug1, slug2):
    if cat not in CATS or slug1 == slug2:
        abort(404)
    cache = get_data(region=_region()) or {}
    first = _primary_row_for_slug(cache, cat, slug1)
    second = _primary_row_for_slug(cache, cat, slug2)
    if not first or not second:
        abort(404)
    specs_a = dict(_part_specs(cat, first))
    specs_b = dict(_part_specs(cat, second))
    labels = list(dict.fromkeys(list(specs_a) + list(specs_b)))
    region = _region()
    buy_a = _exact_retailer_url(first, region)
    buy_b = _exact_retailer_url(second, region)
    url = _region_url(url_for("compare_parts_page", cat=cat, slug1=slug1, slug2=slug2))
    title = f"{first.get('name')} vs {second.get('name')}"
    meta_description = f"{title}: prices, value and specifications side by side."
    return render_template(
        "compare_parts.html", cats=CATS, cat=cat, meta=CATS[cat],
        first=first, second=second, specs_a=specs_a, specs_b=specs_b,
        labels=labels, first_slug=slug1, second_slug=slug2,
        buy_a=_signed_go_path(buy_a, cat, first.get("price")) if buy_a else None,
        buy_b=_signed_go_path(buy_b, cat, second.get("price")) if buy_b else None,
        canonical_url=url, meta_description=meta_description,
        region_noindex=not (first.get("price") or second.get("price")),
        og_title=title, og_description=meta_description,
    )


@app.route("/cheapest/<cat>")
def cheapest_page(cat):
    if cat not in CATS:
        abort(404)
    region = _region()
    extra = LEADERBOARD_EXTRAS.get(cat)
    rows = [
        row for row in _rows(cat)
        if isinstance(row, dict) and row.get("price") and is_eligible(cat, row)
        and (extra is None or extra(row))
    ]
    metric, label = {
        "storage": ("price_per_gb", "price per GB"),
        "memory": ("price_per_gb", "price per GB"),
        "psu": ("price_per_watt", "price per watt"),
    }.get(cat, ("price", "price"))
    rows = [row for row in rows if row.get(metric) is not None]
    rows.sort(key=lambda row: row.get(metric) or 1e9)
    items = []
    for row in rows[:12]:
        exact = _exact_retailer_url(row, region)
        items.append({
            "row": row,
            "spec": _part_spec(cat, row),
            "url": url_for("part_page", cat=cat, slug=part_slug(row.get("name") or "")),
            "buy_url": _signed_go_path(exact, cat, row.get("price")) if exact else None,
        })
    url = _region_url(url_for("cheapest_page", cat=cat))
    title = f"Cheapest {CATS[cat]['title']} by {label}"
    return render_template(
        "cheapest.html", cats=CATS, cat=cat, meta=CATS[cat],
        items=items, metric=metric, metric_label=label, canonical_url=url,
        meta_description=f"{title} from the current estimated price dataset.",
        og_title=title, og_description=f"{title} from the current dataset.",
    )


@app.route("/part/<slug>")
def part_short(slug):
    cache = get_data(region=_region())
    matches = []
    for cat, meta in CATS.items():
        rows = _find_part_matches(cache, cat, slug)
        if rows:
            matches.append({"cat": cat, "title": meta["title"], "name": rows[0].get("name")})
    if not matches:
        abort(404)
    if len(matches) == 1:
        target = _region_path(_region()) + url_for(
            "part_page", cat=matches[0]["cat"], slug=slug
        )
        return redirect(target, code=301)
    return render_template("part_choose.html", slug=slug, matches=matches, cats=CATS)


@app.errorhandler(404)
def not_found(error):
    if request.path.startswith("/api/"):
        return jsonify({"error": "not found"}), 404
    return render_template("404.html", cats=CATS), 404


@app.route("/leaderboard")
def leaderboard():
    cache = get_data(region=_region())
    boards = {}
    if cache:
        for cat, meta in CATS.items():
            rows = [r for r in (cache.get(meta["key"], []) or []) if is_eligible(cat, r) and r.get("value")]
            extra = LEADERBOARD_EXTRAS.get(cat)
            if extra:
                rows = [r for r in rows if extra(r)]
            if cat in ("cpu", "gpu") and any(r.get("price_source") for r in rows):
                rows = [r for r in rows if r.get("price_source")]
            rows = _dedupe_models(cat, rows)
            rows.sort(key=lambda r: r.get("value") or 0, reverse=True)
            boards[cat] = (meta, [dict(r, _spec=_part_spec(cat, r)) for r in rows[:15]])
    return render_template("leaderboard.html", boards=boards, cats=CATS)

@app.route("/savedbuilds")
def savedbuilds():
    return render_template("savedbuilds.html", cats=CATS)

@app.route("/buildtemplates")
def buildtemplates():
    return render_template("buildtemplates.html", cats=CATS)

@app.route("/build")
def build():
    return render_template(
        "build.html",
        cats=CATS,
        newegg_live_quote=newegg_quote.enabled() and _region() == "us",
    )

@app.route("/compare")
def compare():
    cat = request.args.get("cat", "cpu")
    if cat not in CATS:
        cat = "cpu"
    canonical = _region_url(url_for("compare", cat=cat))
    return render_template(
        "compare.html", cat=cat, meta=CATS[cat], cats=CATS,
        canonical_url=canonical,
        meta_description=(
            f"Compare {CATS[cat]['title'].lower()} by price, value and specs."
        ),
    )

@app.route("/sw.js")
def service_worker():
    from flask import send_from_directory
    return send_from_directory(
        os.path.join(app.root_path, "static"), "sw.js",
        mimetype="application/javascript", max_age=0,
    )

@app.route("/health")
def health():
    """Health check for uptime monitors. Does not start a scrape."""
    data_dir = os.path.join(os.path.dirname(__file__), "data")
    regions = []
    region_status = {}
    now = _time.time()
    for region in SUPPORTED_REGIONS:
        has_file = (os.path.exists(os.path.join(data_dir, f"cache_{region}.json"))
                    or os.path.exists(os.path.join(data_dir, f"cache_{region}.json.gz")))
        if not has_file:
            continue
        regions.append(region)
        meta = cache_metadata(region)
        saved = meta.get("saved_at")
        age = (now - float(saved)) / 3600 if saved else None
        region_status[region] = {
            "available": bool(meta.get("available")),
            "age_hours": round(age, 1) if age is not None else None,
            "fresh": age is not None and age <= HEALTH_CACHE_MAX_AGE_HOURS,
        }
    us_meta = cache_metadata("us")
    us_saved = us_meta.get("saved_at")
    us_age = (now - float(us_saved)) / 3600 if us_saved else None
    us_available = bool(us_meta.get("available"))
    ok = (us_available and us_age is not None
          and us_age <= HEALTH_CACHE_MAX_AGE_HOURS
          and all(status["fresh"] for status in region_status.values()))
    body = {
        "status": "ok" if ok else "degraded",
        "cache": {
            "available": us_available,
            "saved_at": us_meta.get("saved_at_iso"),
            "age_hours": round(us_age, 1) if us_age is not None else None,
            "max_age_hours": HEALTH_CACHE_MAX_AGE_HOURS,
            "counts": us_meta.get("counts") or {},
        },
        "regions": regions,
        "region_status": region_status,
        "scraping": is_scraping(),
    }
    with _CSP_LOCK:
        recent_csp = [r for r in _CSP_REPORTS if now - r["at"] <= 3600]
        body["csp"] = {
            "reports_1h": len(recent_csp),
            "total": _CSP_STATS["count"],
            "last_report": _CSP_STATS["last"],
        }
    _ensure_deal_health_loaded()
    with _deal_health_lock:
        entries_map = _deal_health.get("entries")
        entries = (
            [item for item in entries_map.values() if isinstance(item, dict)]
            if isinstance(entries_map, dict) else []
        )
        body["deal_links"] = {
            "checked_at": _deal_health.get("checked_at"),
            "stored": len(entries),
            "alive": sum(1 for e in entries if isinstance(e, dict) and e.get("status") == "alive"),
            "dead": sum(1 for e in entries if isinstance(e, dict) and e.get("status") == "dead"),
            "blocked": sum(1 for e in entries if isinstance(e, dict) and e.get("status") == "blocked"),
        }
        if _deal_health.get("last_error"):
            body["deal_links"]["error"] = _deal_health["last_error"]
    if _deal_health.get("last_error") or not _deal_health.get("loaded"):
        ok = False
        body["status"] = "degraded"
    body["latency"] = _latency_summary()
    body["vitals"] = _vitals_summary()
    return jsonify(body), (200 if ok else 503)


@app.route("/api/status")
def api_status():
    _ensure_deals_loaded()
    return jsonify({"scraping": is_scraping(),
                    "deals": {"updated": _deals_cache.get("at"),
                              "sources": _deals_cache.get("sources") or {}}})

@app.route("/api/history")
def api_history():
    retry = _rate_limited("api_history", 120)
    if retry:
        return _rate_response(retry)
    cat = request.args.get("cat", "")
    name = request.args.get("name", "")
    if not cat or not name:
        return jsonify({"history": []})
    return jsonify({"history": get_price_history(cat, name, _region())})

@app.route("/api/liveprice")
def api_liveprice():
    return jsonify({"price": None, "note": "Live retailer prices are not available. Use the retailer links shown in the table."}), 410

PLACEHOLDER_LABELS = {"cpu": "CPU", "gpu": "GPU", "memory": "RAM", "storage": "SSD", "psu": "PSU",
                      "motherboard": "BOARD", "case": "CASE", "cooler": "COOLER", "prebuilt": "PC",
                      "monitor": "MONITOR", "keyboard": "KEYS", "mouse": "MOUSE", "headphones": "AUDIO",
                      "network": "NET", "ups": "UPS", "sound": "SND", "webcam": "CAM", "speakers": "SPK", "external_storage": "EXT", "router": "RTR", "thermal_paste": "TP", "surge_protector": "SRG"}

@app.route("/api/image")
def api_image():
    q = request.args.get("q", "").strip()[:200]
    link = (request.args.get("link") or "").strip()[:2000] or None
    cat = request.args.get("cat", "")
    if _rate_limited("api_image", 60):
        return redirect(url_for("api_placeholder", cat=cat), code=302)
    if not q:
        return ("", 204)
    if not _IMAGE_PROXY_SLOTS.acquire(blocking=False):
        return redirect(url_for("api_placeholder", cat=cat), code=302)
    try:
        url = find_photo(q, link)
    finally:
        _IMAGE_PROXY_SLOTS.release()
    if url:
        return redirect(url, code=302)
    return redirect(url_for("api_placeholder", cat=cat), code=302)

@app.route("/api/placeholder")
def api_placeholder():
    label = PLACEHOLDER_LABELS.get(request.args.get("cat", ""), "PART")
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="96" height="96" viewBox="0 0 96 96">'
           '<rect width="96" height="96" rx="8" fill="#0f172a"/>'
           '<text x="48" y="54" text-anchor="middle" font-family="Arial,sans-serif" '
           'font-size="15" font-weight="700" fill="#64748b">' + label + '</text></svg>')
    return Response(svg, mimetype="image/svg+xml")


@app.route("/api/deal-image")
def api_deal_image():
    url = (request.args.get("url") or "").strip()[:2000]
    cat = request.args.get("cat") or ""
    if _rate_limited("api_deal_image", 180):
        return redirect(url_for("api_placeholder", cat=cat), code=302)
    if not _IMAGE_PROXY_SLOTS.acquire(blocking=False):
        return redirect(url_for("api_placeholder", cat=cat), code=302)
    try:
        payload = deal_images.fetch(url, request.args.get("w", 160))
    finally:
        _IMAGE_PROXY_SLOTS.release()
    if not payload:
        return redirect(url_for("api_placeholder", cat=cat), code=302)
    return Response(
        payload, mimetype="image/webp",
        headers={"Cache-Control": "public, max-age=604800, immutable"},
    )


@app.route("/api/autobuild")
def api_autobuild():
    retry = _rate_limited("api_autobuild", 20)
    if retry:
        return _rate_response(retry)
    try:
        budget = float(request.args.get("budget", "1000"))
    except ValueError:
        return jsonify({"ok": False, "message": "Budget must be a number."}), 400
    if not math.isfinite(budget) or budget < 300 or budget > 10000:
        return jsonify({"ok": False, "message": "Choose a budget between 300 and 10,000."}), 400
    cache = get_data(region=_region()) or {}
    return jsonify(build_within_budget(cache, budget))


@app.route("/api/newegg-quote", methods=["POST"])
def api_newegg_quote():
    """Optional live Newegg quote for the parts selected in the build form."""
    retry = _rate_limited("api_newegg_quote", 8)
    if retry:
        return _rate_response(retry)
    if not newegg_quote.enabled():
        return jsonify({
            "ok": False,
            "message": "Live Newegg quotes are not enabled on this deployment.",
        }), 503
    if _region() != "us":
        return jsonify({
            "ok": False,
            "message": "Live Newegg quotes are available for the US region only.",
        }), 503
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "message": "Invalid request body."}), 400
    budget = _finite_float(data.get("budget", 1000))
    if budget is None:
        return jsonify({"ok": False, "message": "Budget must be a number."}), 400
    if budget < 300 or budget > 10000:
        return jsonify({
            "ok": False,
            "message": "Choose a budget between 300 and 10,000.",
        }), 400
    use_case = str(data.get("use_case") or "gaming")
    if use_case not in {"gaming", "productivity", "general"}:
        use_case = "gaming"
    raw_parts = data.get("parts")
    if not isinstance(raw_parts, dict):
        return jsonify({"ok": False, "message": "No build parts were selected."}), 400
    cache = get_data(region=_region()) or {}
    parts = {}
    for cat in newegg_quote.CATEGORY_ORDER:
        entry = raw_parts.get(cat)
        if not isinstance(entry, dict):
            continue
        name = " ".join(str(entry.get("name") or "").split())[:240]
        if not name:
            continue
        row = next(
            (
                r for r in cache.get(CATS[cat]["key"], [])
                if " ".join(str(r.get("name") or "").split()) == name
            ),
            None,
        )
        if not row:
            continue
        catalog_price = row.get("price")
        try:
            catalog_price = float(catalog_price)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(catalog_price) or catalog_price <= 0:
            continue
        parts[cat] = {
            "name": name,
            "catalog_price": round(catalog_price, 2),
            "query": newegg_quote.query_for_part(cat, row),
        }
    if not parts:
        return jsonify({
            "ok": False,
            "message": "Those parts are not in the current dataset.",
        }), 400
    if not _QUOTE_SLOTS.acquire(blocking=False):
        return jsonify({
            "ok": False,
            "message": "Live price check is busy. Try again shortly.",
        }), 503
    try:
        result = newegg_quote.quote(parts, budget, use_case)
    finally:
        _QUOTE_SLOTS.release()
    if not result:
        return jsonify({
            "ok": False,
            "message": "No exact Newegg match is available right now.",
        })
    for item in result.get("items") or []:
        if item.get("url"):
            item["url"] = _signed_go_path(
                item["url"], cat=item.get("category"), price=item.get("price")
            )
    return jsonify(result)


@app.route("/search")
def search():
    retry = _rate_limited("search_page", 120)
    if retry:
        return _rate_response(retry)
    q = (request.args.get("q") or "").strip().lower()
    results = {}
    if q:
        for cat, meta in CATS.items():
            rows = [r for r in _rows(cat) if q in (r.get("name") or "").lower() or q in (r.get("brand") or "").lower() or q in str(r.get("model") or "").lower()]
            if rows:
                results[cat] = (meta, rows[:60])
        if not results:
            analytics.track_async("search_miss", q[:80])
    return render_template("search.html", q=request.args.get("q") or "", results=results, cats=CATS)

SITEMAP_CHUNK = 40000


def _sitemap_base():
    return _page_origin()


def _sitemap_xml_text(urls):
    base = _sitemap_base()
    body = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for url in urls:
        body.append("  <url><loc>%s</loc></url>" % xml_escape(base + url))
    body.append("</urlset>")
    return "\n".join(body)


def _sitemap_xml(urls):
    return Response(_sitemap_xml_text(urls), mimetype="application/xml")


def _core_sitemap_urls():
    paths = ["/", "/deals", "/build", "/compat", "/leaderboard",
             "/guide/best-budget-gaming-pc", "/install", "/methodology",
             "/sources", "/status", "/about", "/contact", "/privacy",
             "/buildtemplates"]
    for cat in CATS:
        paths.append("/category/" + cat)
        paths.append("/cheapest/" + cat)
        for budget in BEST_UNDER_BUDGETS.get(cat, DEFAULT_BEST_BUDGETS):
            paths.append(f"/best/{cat}/under/{budget}")
    urls = []
    for region in _available_regions():
        prefix = _region_path(region)
        for path in paths:
            # Deals are US listings quoted in USD; regional copies would be
            # duplicate content and are marked noindex.
            if path == "/deals" and region != "us":
                continue
            urls.append(prefix + path if path != "/" else prefix + "/")
    return urls


_PART_SITEMAP_CACHE = {}
_PART_SITEMAP_SET_CACHE = {}
_PART_INDEXABLE_SET_CACHE = {}
_SEO_SITEMAP_CACHE = {}
# Keep the sitemap crawl surface bounded; indexability is tracked separately so
# popular long-tail parts are not noindexed just because they rank outside 100.
PART_SITEMAP_LIMIT = 100


def _part_value_key(row):
    try:
        return float(row.get("value") or 0)
    except (TypeError, ValueError):
        return 0.0


def _part_sitemap_sets(region):
    """Eligible, useful part slugs per category, capped for crawl budget."""
    version = cache_metadata(region).get("saved_at")
    if version is not None:
        cached = _PART_SITEMAP_SET_CACHE.get((region, version))
        if cached is not None:
            return cached
    cache = get_data(region=region) or {}
    key = (region, cache.get("_saved_at") or version or id(cache))
    cached = _PART_SITEMAP_SET_CACHE.get(key)
    if cached is not None:
        return cached
    sets = {}
    for cat, meta in CATS.items():
        rows = [
            row for row in cache.get(meta["key"], []) or []
            if isinstance(row, dict)
            and row.get("name")
            and is_eligible(cat, row)
        ]
        rows.sort(key=_part_value_key, reverse=True)
        slugs = set()
        for row in rows:
            slug = part_slug(row["name"])
            if not slug:
                continue
            slugs.add(slug)
            if len(slugs) >= PART_SITEMAP_LIMIT:
                break
        sets[cat] = slugs
    _lru_cache_put(_PART_SITEMAP_SET_CACHE, key, sets)
    return sets


# Only strong current-desktop model families are indexed when they fail the
# full ranking eligibility check for a missing spec field (for example the
# base Corsair RM850x row with no efficiency value). Everything else must pass
# is_eligible(), so used/server/laptop rows stay noindex.
INDEXABLE_DEMAND_RE = _re.compile(
    r"\b(?:Corsair\s+RM(?:850x|750x|1000x|850e|750e|1000e)|"
    r"Samsung\s+990\s*PRO|Samsung\s+9100\s*PRO|"
    r"WD_BLACK\s+SN850X|Crucial\s+T705|SK\s+hynix\s+Platinum\s+P41)\b",
    _re.I,
)


def _part_row_indexable(cat, row):
    if not (isinstance(row, dict) and row.get("name")):
        return False
    if is_eligible(cat, row):
        return True
    try:
        priced = float(row.get("price") or 0) > 0
    except (TypeError, ValueError):
        priced = False
    if not priced:
        return False
    name = str(row.get("name") or "")
    if RANKING_USED_RE.search(name):
        return False
    return bool(INDEXABLE_DEMAND_RE.search(name))


def _part_indexable_sets(region):
    """Part slugs with usable data per category, independent of the sitemap cap."""
    version = cache_metadata(region).get("saved_at")
    if version is not None:
        cached = _PART_INDEXABLE_SET_CACHE.get((region, version))
        if cached is not None:
            return cached
    data = get_data(region=region) or {}
    key = (region, data.get("_saved_at") or version or id(data))
    cached = _PART_INDEXABLE_SET_CACHE.get(key)
    if cached is not None:
        return cached
    sets = {}
    for cat, meta in CATS.items():
        slugs = set()
        for row in data.get(meta["key"], []) or []:
            if not _part_row_indexable(cat, row):
                continue
            slug = part_slug(row["name"])
            if slug:
                slugs.add(slug)
        sets[cat] = slugs
    _lru_cache_put(_PART_INDEXABLE_SET_CACHE, key, sets)
    return sets


def _part_is_indexable(cat, name, region):
    slug = part_slug(name or "")
    if not slug or cat not in CATS:
        return False
    return slug in _part_indexable_sets(region).get(cat, set())


def _seo_sitemap_urls():
    """Bounded price-history and comparison landing pages with real data."""
    urls = []
    for region in _available_regions():
        prefix = _region_path(region)
        cache = get_data(region=region) or {}
        for cat, meta in CATS.items():
            rows = [
                row for row in cache.get(meta["key"], []) or []
                if isinstance(row, dict) and row.get("name") and is_eligible(cat, row)
            ]
            slug_rows = {}
            for row in rows:
                slug = part_slug(row.get("name") or "")
                if slug:
                    slug_rows.setdefault(slug, []).append(row)
            candidates = []
            for slug, group in slug_rows.items():
                variants = _part_variants(cat, group)
                primary = variants[0] if variants else group[0]
                candidates.append((slug, primary))
            candidates.sort(key=lambda item: item[1].get("value") or 0, reverse=True)
            selected = candidates[:80]
            for slug, row in selected:
                history = _row_price_history(cat, row, region)
                if _part_history_stats(history).get("count", 0) >= 2:
                    urls.append(f"{prefix}/price-history/{cat}/{slug}")
            for index, (slug, _row) in enumerate(selected[:8]):
                for second_slug, _second in selected[index + 1:index + 4]:
                    if second_slug != slug:
                        urls.append(
                            f"{prefix}/compare/{cat}/{slug}/vs/{second_slug}"
                        )
    return list(dict.fromkeys(urls))


def _part_sitemap_urls():
    regions = _available_regions()
    key = tuple(
        (region, cache_metadata(region).get("saved_at"))
        for region in regions
    )
    cached = _PART_SITEMAP_CACHE.get(key)
    if cached is not None:
        return cached
    urls = []
    for region in regions:
        prefix = _region_path(region)
        sets = _part_sitemap_sets(region)
        for cat in CATS:
            for slug in sorted(sets.get(cat, ())):
                urls.append(f"{prefix}/part/{cat}/{slug}")
    if len(_PART_SITEMAP_CACHE) > 4:
        _PART_SITEMAP_CACHE.clear()
    _PART_SITEMAP_CACHE[key] = urls
    return urls


def _part_sitemap_chunks():
    urls = _part_sitemap_urls()
    return [urls[i:i + SITEMAP_CHUNK] for i in range(0, len(urls), SITEMAP_CHUNK)] or [[]]


@app.route("/sitemap.xml")
def sitemap():
    base = _sitemap_base()
    chunks = _part_sitemap_chunks()
    body = ['<?xml version="1.0" encoding="UTF-8"?>', '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    body.append("  <sitemap><loc>%s</loc></sitemap>" % xml_escape(base + "/sitemap-core.xml"))
    body.append("  <sitemap><loc>%s</loc></sitemap>" % xml_escape(base + "/sitemap-seo.xml"))
    for i in range(1, len(chunks) + 1):
        body.append("  <sitemap><loc>%s</loc></sitemap>" % xml_escape(
            base + "/sitemap-parts-%d.xml" % i
        ))
    body.append("</sitemapindex>")
    return Response("\n".join(body), mimetype="application/xml")


@app.route("/sitemap-core.xml")
def sitemap_core():
    return _sitemap_xml(_core_sitemap_urls())


def _seo_sitemap_xml():
    regions = _available_regions()
    key = (
        _sitemap_base(),
        tuple(
            (region, cache_metadata(region).get("saved_at"))
            for region in regions
        ),
    )
    cached = _SEO_SITEMAP_CACHE.get(key)
    if cached is not None:
        return cached
    body = _sitemap_xml_text(_seo_sitemap_urls())
    if len(_SEO_SITEMAP_CACHE) > 4:
        _SEO_SITEMAP_CACHE.clear()
    _SEO_SITEMAP_CACHE[key] = body
    return body


@app.route("/sitemap-seo.xml")
def sitemap_seo():
    retry = _rate_limited("sitemap_seo", 120)
    if retry:
        return ("Too many requests", 429, {"Retry-After": str(retry)})
    return Response(_seo_sitemap_xml(), mimetype="application/xml")


@app.route("/sitemap-parts.xml")
def sitemap_parts():
    return redirect(url_for("sitemap_parts_chunk", chunk=1), code=302)


@app.route("/sitemap-parts-<int:chunk>.xml")
def sitemap_parts_chunk(chunk):
    chunks = _part_sitemap_chunks()
    if chunk < 1 or chunk > len(chunks):
        abort(404)
    return _sitemap_xml(chunks[chunk - 1])


@app.route("/robots.txt")
def robots():
    base = _sitemap_base()
    return Response(
        "User-agent: *\nAllow: /\nDisallow: /account\nDisallow: /admin/\nDisallow: /alerts/\nDisallow: /api/\nDisallow: /newsletter/confirm\nDisallow: /newsletter/unsubscribe\nSitemap: %s/sitemap.xml\n" % base,
        mimetype="text/plain",
    )


@app.route("/guide/best-budget-gaming-pc")
def guide_budget():
    return render_template("guide_budget.html", cats=CATS)


@app.route("/api/alerts", methods=["POST"])
def api_alerts():
    retry = _rate_limited("api_alerts", 10)
    if retry:
        return _rate_response(retry)
    if not alert_store.enabled():
        return jsonify({"ok": False, "message": "Email alerts are not configured on this deployment yet."}), 503
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "message": "Invalid request body."}), 400
    email = str(data.get("email") or "").strip()
    cat = str(data.get("cat") or "")
    name = str(data.get("name") or "")
    target = _finite_float(data.get("target"))
    region = str(data.get("region") or "").strip()
    if region not in REGION_CURRENCY:
        region = _region()
    if not _re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email) or len(email) > 200:
        return jsonify({"ok": False, "message": "Enter a valid email address."}), 400
    if data.get("consent") is not True:
        return jsonify({"ok": False, "message": "Please agree to receive the alert email."}), 400
    if cat not in CATS or not name or target is None or target <= 0 or target > 100000:
        return jsonify({"ok": False, "message": "Invalid part or target price."}), 400
    cache = get_data(region=region) or {}
    rows = cache.get(CATS[cat]["key"], []) or []
    row = next(
        (r for r in rows if isinstance(r, dict) and r.get("name") == name),
        None,
    )
    if not row:
        return jsonify({"ok": False, "message": "That part is not in the current dataset."}), 404
    base_url = _site_origin()
    if not base_url:
        return jsonify({
            "ok": False,
            "message": "Email alerts are not configured on this deployment yet.",
        }), 503
    ok, message = alert_store.subscribe(
        email, cat, name, target, region, part_slug(name), base_url
    )
    if not ok:
        logger.warning("alert subscribe failed: %s", message)
        return jsonify({"ok": False, "message": "Could not send the confirmation email. Try again later."}), 502
    return jsonify({"ok": True, "message": message or "Check your inbox to confirm the alert."})


_ALERT_HEADERS = {
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex",
    "Referrer-Policy": "no-referrer",
}


@app.route("/alerts/manage", methods=["GET", "POST"])
def alerts_manage():
    retry = _rate_limited("alerts_manage", 60)
    if retry:
        return ("Too many requests. Try again shortly.", 429,
                {**_ALERT_HEADERS, "Retry-After": str(retry)})
    token = (request.values.get("token") or "").strip()
    record = alert_store.lookup(token) if token else None
    if record is alert_store.STORAGE_ERROR:
        return render_template("alert_result.html", cats=CATS, ok=False,
                               action="error"), 503, _ALERT_HEADERS
    if not record:
        return render_template("alert_result.html", cats=CATS, ok=False,
                               action="manage", message="Manage link not found."), 404, _ALERT_HEADERS
    record_region = str(record.get("region") or "us").strip().lower()
    if record_region not in REGION_CURRENCY:
        record_region = "us"
    record_symbol = CURRENCY_SYMBOL.get(
        REGION_CURRENCY.get(record_region, "USD"), "$"
    )
    g.currency_symbol_override = record_symbol
    if request.method == "GET":
        return render_template(
            "alert_manage.html", cats=CATS, record=record, token=token,
            currency_symbol=record_symbol,
        ), 200, _ALERT_HEADERS
    action = request.form.get("action") or ""
    if action == "unsubscribe":
        result = alert_store.unsubscribe(token)
        if result is None:
            return render_template("alert_result.html", cats=CATS, ok=False,
                                   action="error"), 503, _ALERT_HEADERS
        return render_template("alert_result.html", cats=CATS, ok=bool(result),
                               action="unsubscribe"), (
            200 if result else 404
        ), _ALERT_HEADERS
    if action == "update":
        try:
            target = float(request.form.get("target") or "")
        except (TypeError, ValueError):
            target = None
        if target is None or not math.isfinite(target) or target <= 0 or target > 100000:
            return render_template(
                "alert_manage.html", cats=CATS, record=record, token=token,
                currency_symbol=record_symbol,
                error="Enter a target price between 0 and 100,000.",
            ), 400, _ALERT_HEADERS
        base_url = _site_origin()
        if not base_url:
            return render_template(
                "alert_result.html", cats=CATS, ok=False, action="error",
                message="Email delivery is not configured.",
            ), 503, _ALERT_HEADERS
        ok, message = alert_store.subscribe(
            record["email"], record["cat"], record["name"], target,
            record.get("region") or "us", record.get("slug") or "",
            base_url,
        )
        return render_template(
            "alert_result.html", cats=CATS, ok=ok, action="manage",
            part=record.get("name"), message=message,
            throttled=bool(ok and "recently" in message),
        ), (200 if ok else 502), _ALERT_HEADERS
    return render_template("alert_manage.html", cats=CATS, record=record,
                           token=token, currency_symbol=record_symbol,
                           error="Unknown action."), 400, _ALERT_HEADERS


@app.route("/alerts/confirm", methods=["GET", "POST"])
def alerts_confirm():
    retry = _rate_limited("alerts_confirm", 60)
    if retry:
        return ("Too many requests. Try again shortly.", 429,
                {**_ALERT_HEADERS, "Retry-After": str(retry)})
    token = (request.values.get("token") or "").strip()
    if request.method == "GET":
        record = alert_store.lookup(token) if token else None
        if record is alert_store.STORAGE_ERROR:
            return render_template("alert_result.html", cats=CATS, ok=False,
                                   action="error"), 503, _ALERT_HEADERS
        if not record:
            return render_template("alert_result.html", cats=CATS, ok=False,
                                   action="confirm"), 404, _ALERT_HEADERS
        return render_template(
            "alert_result.html", cats=CATS, ok=False, action="confirm_pending",
            token=token, part=record.get("name"),
        ), 200, _ALERT_HEADERS
    record = alert_store.confirm(token) if token else None
    if record is alert_store.STORAGE_ERROR:
        return render_template("alert_result.html", cats=CATS, ok=False,
                               action="error"), 503, _ALERT_HEADERS
    return render_template("alert_result.html", cats=CATS, ok=bool(record), action="confirm",
                           part=record.get("name") if record else None), (
        200 if record else 404
    ), _ALERT_HEADERS


@app.route("/alerts/unsubscribe", methods=["GET", "POST"])
def alerts_unsubscribe():
    retry = _rate_limited("alerts_unsubscribe", 60)
    if retry:
        return ("Too many requests. Try again shortly.", 429,
                {**_ALERT_HEADERS, "Retry-After": str(retry)})
    token = (request.values.get("token") or "").strip()
    if request.method == "GET":
        record = alert_store.lookup(token) if token else None
        if record is alert_store.STORAGE_ERROR:
            return render_template("alert_result.html", cats=CATS, ok=False,
                                   action="error"), 503, _ALERT_HEADERS
        if not record:
            return render_template("alert_result.html", cats=CATS, ok=False,
                                   action="unsubscribe"), 404, _ALERT_HEADERS
        return render_template(
            "alert_result.html", cats=CATS, ok=False, action="unsubscribe_pending",
            token=token, part=record.get("name"),
        ), 200, _ALERT_HEADERS
    result = alert_store.unsubscribe(token) if token else False
    if result is None:
        return render_template("alert_result.html", cats=CATS, ok=False,
                               action="error"), 503, _ALERT_HEADERS
    return render_template("alert_result.html", cats=CATS, ok=result, action="unsubscribe"), (
        200 if result else 404
    ), _ALERT_HEADERS


def _alert_price(cat, name, region):
    cache = get_data(region=region) or {}
    try:
        saved_at = float(cache.get("_saved_at") or 0)
    except (TypeError, ValueError):
        saved_at = 0
    # Never email a target hit from a snapshot that is days old or from a
    # category the last scrape had to retain because its source failed.
    if not saved_at or _time.time() - saved_at > 48 * 3600:
        return None
    key = CATS.get(cat, {}).get("key", "")
    if key in (cache.get("_kept_previous") or []):
        return None
    rows = cache.get(key, []) or []
    row = next((r for r in rows if r.get("name") == name), None)
    return row.get("price") if row else None


def _resend_signature_ok(raw):
    secret = os.environ.get("RESEND_WEBHOOK_SECRET") or ""
    if not secret:
        return False
    message_id = request.headers.get("svix-id") or ""
    timestamp = request.headers.get("svix-timestamp") or ""
    signatures = request.headers.get("svix-signature") or ""
    if not (message_id and timestamp and signatures):
        return False
    try:
        stamp = int(timestamp)
    except ValueError:
        return False
    if abs(_time.time() - stamp) > 300:
        return False
    encoded = secret[6:] if secret.startswith("whsec_") else secret
    try:
        key = base64.b64decode(encoded)
    except (TypeError, ValueError):
        return False
    expected = base64.b64encode(
        hmac.new(
            key,
            f"{message_id}.{timestamp}.".encode("utf-8") + raw,
            hashlib.sha256,
        ).digest()
    ).decode("ascii")
    for part in signatures.split():
        if part.startswith("v1,") and _token_equal(part[3:], expected):
            return True
    return False


@app.route("/api/resend-webhook", methods=["POST"])
def resend_webhook():
    """Handle Resend bounce/complaint events after Svix signature validation."""
    if not os.environ.get("RESEND_WEBHOOK_SECRET"):
        return jsonify({"error": "not configured"}), 404
    raw = request.get_data(cache=False)[:65536]
    if not _resend_signature_ok(raw):
        return jsonify({"error": "invalid signature"}), 403
    try:
        payload = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    event = str(payload.get("type") or "")
    if event in ("email.bounced", "email.complained"):
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        recipients = data.get("to") or []
        if isinstance(recipients, str):
            recipients = [recipients]
        failed = False
        for email in recipients[:10]:
            email_key = str(email or "").strip().lower()
            alert_result = alert_store.suppress(email_key, reason=event)
            newsletter_ok = newsletter_store.suppress(email_key, persist=False)
            account_ok = account_store.suppress(email_key, persist=False)
            if alert_result is None or newsletter_ok is False or account_ok is False:
                failed = True
            logger.warning(
                "resend %s suppressed address=%s (alerts=%s newsletter=%s account=%s)",
                event, hashlib.sha256(email_key.encode("utf-8")).hexdigest()[:12],
                alert_result, newsletter_ok, account_ok,
            )
        if failed:
            return jsonify({"error": "suppression store unavailable"}), 503
    return "", 204


@app.route("/api/alerts/digest", methods=["POST"])
def api_alerts_digest():
    expected = os.environ.get("ALERT_CRON_TOKEN")
    if not expected:
        return jsonify({"ok": False, "error": "alert cron token is not configured"}), 403
    token = request.headers.get("X-Alert-Token") or request.form.get("token")
    if not _token_equal(token, expected):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    if not alert_store.enabled():
        return jsonify({"ok": False, "error": "email alerts are not configured"}), 503
    base_url = _site_origin()
    if not base_url:
        return jsonify({"ok": False, "error": "canonical site origin is not configured"}), 503
    if not _BATCH_JOB_SLOTS.acquire(blocking=False):
        return jsonify({"ok": False, "error": "batch job already running"}), 503
    try:
        result = alert_store.digest(
            _alert_price, base_url
        )
    finally:
        _BATCH_JOB_SLOTS.release()
    if result.get("error") or (result.get("failed") or 0) > 0:
        return jsonify({"ok": False, **result}), 503
    return jsonify({"ok": True, **result})


@app.route("/api/alerts/run", methods=["POST"])
def api_alerts_run():
    expected = os.environ.get("ALERT_CRON_TOKEN")
    if not expected:
        return jsonify({"ok": False, "error": "alert cron token is not configured"}), 403
    token = request.headers.get("X-Alert-Token") or request.form.get("token")
    if not _token_equal(token, expected):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    if not alert_store.enabled():
        return jsonify({"ok": False, "error": "email alerts are not configured"}), 503
    base_url = _site_origin()
    if not base_url:
        return jsonify({"ok": False, "error": "canonical site origin is not configured"}), 503
    if not _BATCH_JOB_SLOTS.acquire(blocking=False):
        return jsonify({"ok": False, "error": "batch job already running"}), 503
    try:
        result = alert_store.run(
            _alert_price, base_url
        )
    finally:
        _BATCH_JOB_SLOTS.release()
    if result.get("error") or (result.get("failed") or 0) > 0:
        return jsonify({"ok": False, **result}), 503
    return jsonify({"ok": True, **result})


_ACCOUNT_HEADERS = {
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex",
    "Referrer-Policy": "no-referrer",
}


def _account_session_token():
    return (request.cookies.get(account_store.SESSION_COOKIE) or "").strip()


@app.route("/account")
def account_page():
    retry = _rate_limited("account_page", 20)
    if retry:
        return ("Too many requests. Try again shortly.", 429,
                {**_ACCOUNT_HEADERS, "Retry-After": str(retry)})
    record = account_store.lookup_session(_account_session_token())
    return render_template(
        "account.html", account=account_store.public_state(record),
        account_enabled=mailer.enabled(),
    ), 200, _ACCOUNT_HEADERS


@app.route("/account/login", methods=["POST"])
def account_login():
    retry = _rate_limited("account_login", 5)
    if retry:
        return ("Too many requests. Try again shortly.", 429,
                {**_ACCOUNT_HEADERS, "Retry-After": str(retry)})
    email = str(request.form.get("email") or "").strip().lower()
    if _is_cross_site_browser_request():
        return ("Forbidden", 403, _ACCOUNT_HEADERS)
    if request.form.get("website"):
        return render_template("account_result.html", action="sent", email=""), 200, _ACCOUNT_HEADERS
    base_url = _site_origin()
    # Never reveal whether an address exists. Delivery errors are logged by the
    # mailer and the visitor gets the same response. Do not derive emailed links
    # from an unconfigured/attacker-controlled Host header.
    if base_url:
        account_store.request_magic(email, base_url)
    else:
        logger.warning("account magic link skipped: canonical site origin is not configured")
    return render_template("account_result.html", action="sent", email=email), 200, _ACCOUNT_HEADERS


@app.route("/account/verify", methods=["GET", "POST"])
def account_verify():
    retry = _rate_limited("account_verify", 20)
    if retry:
        return ("Too many requests. Try again shortly.", 429,
                {**_ACCOUNT_HEADERS, "Retry-After": str(retry)})
    if request.method == "POST" and _is_cross_site_browser_request():
        return ("Forbidden", 403, _ACCOUNT_HEADERS)
    token = (request.values.get("token") or "").strip()
    if request.method == "GET":
        return render_template("account_result.html", action="verify_pending",
                               token=token), 200, _ACCOUNT_HEADERS
    record, session_token = account_store.verify_magic(token)
    if not record or not session_token:
        return render_template("account_result.html", action="verify",
                               ok=False), 404, _ACCOUNT_HEADERS
    response = redirect(_regional_location(url_for("account_page")))
    response.set_cookie(
        account_store.SESSION_COOKIE, session_token,
        max_age=account_store.SESSION_TTL, httponly=True,
        samesite="Lax", secure=_request_is_https(), path="/",
    )
    return response, 303, _ACCOUNT_HEADERS


@app.route("/account/logout", methods=["POST"])
def account_logout():
    if _is_cross_site_browser_request():
        return ("Forbidden", 403, _ACCOUNT_HEADERS)
    token = _account_session_token()
    if token and not account_store.logout(token):
        logger.warning("account logout revocation did not persist")
    response = redirect(_regional_location(url_for("index")))
    response.delete_cookie(account_store.SESSION_COOKIE, path="/")
    return response, 303, _ACCOUNT_HEADERS


@app.route("/api/account")
def api_account():
    retry = _rate_limited("api_account", 120)
    if retry:
        return _rate_response(retry)
    record = account_store.lookup_session(_account_session_token())
    if not record:
        return jsonify({"ok": False, "error": "not signed in"}), 401
    return jsonify({"ok": True, **account_store.public_state(record)})


@app.route("/api/account/state", methods=["GET", "POST"])
def api_account_state():
    retry = _rate_limited("api_account_state", 120)
    if retry:
        return _rate_response(retry)
    token = _account_session_token()
    record = account_store.lookup_session(token)
    if not record:
        return jsonify({"ok": False, "error": "not signed in"}), 401
    if request.method == "GET":
        return jsonify({"ok": True, **account_store.public_state(record)})
    if _is_cross_site_browser_request():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "invalid body"}), 400
    saved = account_store.save_state(token, payload)
    if saved is None:
        return jsonify({"ok": False, "error": "could not save"}), 503
    return jsonify({"ok": True, **saved})


@app.route("/notifications")
def notifications_page():
    return render_template(
        "notifications.html", push_enabled=push_store.enabled(),
        vapid_public_key=push_store.public_key(),
    ), 200, _ACCOUNT_HEADERS


@app.route("/api/push/key")
def api_push_key():
    return jsonify({
        "enabled": push_store.enabled(),
        "publicKey": push_store.public_key() if push_store.enabled() else "",
    })


@app.route("/api/push/subscribe", methods=["POST"])
def api_push_subscribe():
    retry = _rate_limited("push_subscribe", 20)
    if retry:
        return _rate_response(retry)
    if not push_store.enabled():
        return jsonify({"ok": False, "error": "push is not configured"}), 503
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "invalid body"}), 400
    result = push_store.subscribe(
        data.get("subscription") if isinstance(data.get("subscription"), dict) else data,
        region=str(data.get("region") or "us"),
        topics=data.get("topics") if isinstance(data.get("topics"), list) else [],
        client_key=_client_ip(),
    )
    if result is None:
        return jsonify({
            "ok": False, "error": "push store is unavailable",
        }), 503
    if not result:
        return jsonify({"ok": False, "error": "invalid subscription"}), 400
    return jsonify({"ok": True, "message": "Browser notifications are enabled."})


@app.route("/api/push/unsubscribe", methods=["POST"])
def api_push_unsubscribe():
    retry = _rate_limited("push_unsubscribe", 20)
    if retry:
        return _rate_response(retry)
    data = request.get_json(silent=True) or {}
    endpoint = str((data.get("endpoint") if isinstance(data, dict) else "") or "")
    result = push_store.unsubscribe(endpoint)
    if result is None:
        return jsonify({"ok": False}), 503
    return jsonify({"ok": True})


@app.route("/api/push/send", methods=["POST"])
def api_push_send():
    expected = os.environ.get("ALERT_CRON_TOKEN")
    if not expected:
        return jsonify({"ok": False, "error": "alert cron token is not configured"}), 403
    token = request.headers.get("X-Alert-Token") or request.form.get("token")
    if not _token_equal(token, expected):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    if not push_store.enabled():
        return jsonify({"ok": False, "error": "push is not configured"}), 503
    base_url = _site_origin()
    if not base_url:
        return jsonify({"ok": False, "error": "canonical site origin is not configured"}), 503
    if not _BATCH_JOB_SLOTS.acquire(blocking=False):
        return jsonify({"ok": False, "error": "batch job already running"}), 503
    try:
        result = push_store.send(fetch_deals("newest"), base_url)
    finally:
        _BATCH_JOB_SLOTS.release()
    ok = bool(result.get("ok")) and not (result.get("failed") or 0) > 0
    if not ok and result.get("ok"):
        result = dict(result, ok=False)
    return jsonify(result), (200 if ok else 503)


_NEWSLETTER_HEADERS = {
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex",
    "Referrer-Policy": "no-referrer",
}


@app.route("/newsletter")
def newsletter_page():
    return render_template("newsletter.html"), 200, _NEWSLETTER_HEADERS


@app.route("/newsletter/subscribe", methods=["POST"])
def newsletter_subscribe():
    retry = _rate_limited("newsletter_subscribe", 5)
    if retry:
        return ("Too many requests. Try again shortly.", 429,
                {**_NEWSLETTER_HEADERS, "Retry-After": str(retry)})
    if request.form.get("website"):
        return render_template("newsletter_result.html", action="confirm", ok=True, email=""), 200, _NEWSLETTER_HEADERS
    email = str(request.form.get("email") or "").strip().lower()
    consent = request.form.get("consent") == "1"
    if (not consent
            or not _re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email)
            or len(email) > 200):
        return render_template(
            "newsletter_result.html", action="error",
            message="Enter a valid email address and agree to receive the email.",
        ), 400, _NEWSLETTER_HEADERS
    base_url = _site_origin()
    if not newsletter_store.enabled() or not base_url:
        return render_template("newsletter_result.html", action="error",
                               message="Email delivery is not configured."), 503, _NEWSLETTER_HEADERS
    result = newsletter_store.subscribe(email, base_url)
    if result == "throttled":
        return render_template("newsletter_result.html", action="throttled",
                               email=email), 429, _NEWSLETTER_HEADERS
    if not result:
        return render_template(
            "newsletter_result.html", action="error",
            message="Could not send the confirmation email. Try again later.",
        ), 502, _NEWSLETTER_HEADERS
    return render_template("newsletter_result.html", action="sent",
                           email=email), 200, _NEWSLETTER_HEADERS


@app.route("/newsletter/confirm", methods=["GET", "POST"])
def newsletter_confirm():
    retry = _rate_limited("newsletter_confirm", 20)
    if retry:
        return ("Too many requests. Try again shortly.", 429,
                {**_NEWSLETTER_HEADERS, "Retry-After": str(retry)})
    token = (request.values.get("token") or "").strip()
    if request.method == "GET":
        record = newsletter_store.lookup(token) if token else None
        if record is newsletter_store.STORAGE_ERROR:
            return render_template("newsletter_result.html", action="error",
                                   message="We could not reach the newsletter store. Please try again in a few minutes."), 503, _NEWSLETTER_HEADERS
        if not record:
            return render_template("newsletter_result.html", action="confirm",
                                   ok=False), 404, _NEWSLETTER_HEADERS
        return render_template("newsletter_result.html", action="confirm_pending",
                               token=token, email=record.get("email")), 200, _NEWSLETTER_HEADERS
    record = newsletter_store.confirm(token) if token else None
    if record is newsletter_store.STORAGE_ERROR:
        return render_template("newsletter_result.html", action="error",
                               message="We could not reach the newsletter store. Please try again in a few minutes."), 503, _NEWSLETTER_HEADERS
    return render_template(
        "newsletter_result.html", action="confirm", ok=bool(record),
        email=record.get("email") if record else "",
    ), (200 if record else 404), _NEWSLETTER_HEADERS


@app.route("/newsletter/unsubscribe", methods=["GET", "POST"])
def newsletter_unsubscribe():
    retry = _rate_limited("newsletter_unsubscribe", 20)
    if retry:
        return ("Too many requests. Try again shortly.", 429,
                {**_NEWSLETTER_HEADERS, "Retry-After": str(retry)})
    token = (request.values.get("token") or "").strip()
    if request.method == "GET":
        record = newsletter_store.lookup(token) if token else None
        if record is newsletter_store.STORAGE_ERROR:
            return render_template("newsletter_result.html", action="error",
                                   message="We could not reach the newsletter store. Please try again in a few minutes."), 503, _NEWSLETTER_HEADERS
        if not record:
            return render_template("newsletter_result.html", action="unsubscribe",
                                   ok=False), 404, _NEWSLETTER_HEADERS
        return render_template("newsletter_result.html", action="unsubscribe_pending",
                               token=token, email=record.get("email")), 200, _NEWSLETTER_HEADERS
    ok = newsletter_store.unsubscribe(token) if token else False
    if ok is None:
        return render_template("newsletter_result.html", action="error",
                               message="We could not reach the newsletter store. Please try again in a few minutes."), 503, _NEWSLETTER_HEADERS
    return render_template("newsletter_result.html", action="unsubscribe", ok=ok), (
        200 if ok else 404
    ), _NEWSLETTER_HEADERS


@app.route("/api/newsletter/digest", methods=["POST"])
def api_newsletter_digest():
    expected = os.environ.get("ALERT_CRON_TOKEN")
    if not expected:
        return jsonify({"ok": False, "error": "alert cron token is not configured"}), 403
    token = request.headers.get("X-Alert-Token") or request.form.get("token")
    if not _token_equal(token, expected):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    if not newsletter_store.enabled():
        return jsonify({"ok": False, "error": "email is not configured"}), 503
    base_url = _site_origin()
    if not base_url:
        return jsonify({"ok": False, "error": "canonical site origin is not configured"}), 503
    if not _BATCH_JOB_SLOTS.acquire(blocking=False):
        return jsonify({"ok": False, "error": "batch job already running"}), 503
    try:
        result = newsletter_store.send_weekly(
            fetch_deals("newest"), base_url,
        )
    finally:
        _BATCH_JOB_SLOTS.release()
    ok = not result.get("error") and not (result.get("failed") or 0) > 0
    return jsonify({"ok": ok, **result}), (200 if ok else 503)


@app.route("/api/subscribe", methods=["POST"])
def api_subscribe():
    return jsonify({
        "ok": False,
        "message": "Use the weekly newsletter page or the price alert form on a part page.",
    }), 410


if __name__ == "__main__":
    # trigger background scrape (non-blocking)
    get_data(region="us")
    port = int(os.environ.get("PORT", 5000))
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=port, debug=False)
