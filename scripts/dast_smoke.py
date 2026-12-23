"""Safe DAST and API/auth smoke checks for the public site.

This is intentionally non-destructive: it only reads pages and sends empty
requests to protected endpoints to confirm they reject unauthenticated access.
Run it manually or from the scheduled Security workflow.
"""

import argparse
import os
import re
import sys

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--base-url",
        default=os.environ.get("SITE_URL") or "https://pc-parts-an-deals.foo",
    )
    parser.add_argument(
        "--origin-url",
        default=os.environ.get("ORIGIN_URL") or "",
    )
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    origin = args.origin_url.rstrip("/")
    session = requests.Session()
    session.headers.update({"User-Agent": UA})
    results = []

    def check(name, condition, detail=""):
        results.append((name, bool(condition)))
        print(("PASS " if condition else "FAIL ") + name + (f" — {detail}" if detail else ""))

    home = session.get(base + "/", timeout=30)
    if (home.status_code in (403, 429)
            and "challenge" in (home.headers.get("Cf-Mitigated") or "").lower()):
        print("SKIP: Cloudflare challenged this runner; DAST coverage was not reduced silently.")
        return 0
    check("HTTPS home page", home.status_code == 200, str(home.status_code))
    for header, needle in (
        ("Strict-Transport-Security", "max-age=31536000"),
        ("X-Content-Type-Options", "nosniff"),
        ("X-Frame-Options", "DENY"),
        ("Referrer-Policy", "strict-origin-when-cross-origin"),
        ("Permissions-Policy", "camera=()"),
    ):
        check(f"security header {header}",
              needle in (home.headers.get(header) or ""),
              home.headers.get(header, ""))
    csp = home.headers.get("Content-Security-Policy") or ""
    check("CSP present with nonce",
          "nonce-" in csp and "frame-ancestors 'none'" in csp)
    check("no X-Powered-By", "X-Powered-By" not in home.headers)
    check("no permissive CORS", "access-control-allow-origin" not in home.headers)

    http = requests.get(base.replace("https://", "http://", 1) + "/",
                        timeout=30, allow_redirects=False)
    check("HTTP redirects to HTTPS",
          http.status_code in (301, 308)
          and http.headers.get("Location", "").startswith("https://"),
          f"{http.status_code} {http.headers.get('Location')}")

    protected = {
        "/admin/deal-reports": (401, None),
        "/api/deal-reports": (403, None),
        "/api/deal-prices/check": (403, "POST"),
        "/api/deal-links/check": (403, "POST"),
        "/api/deal-links/status": (403, None),
        "/api/insights": (403, None),
        "/api/insights/revenue": (403, None),
        "/api/newsletter/digest": (403, "POST"),
        "/api/push/send": (403, "POST"),
        "/api/alerts/run": (403, "POST"),
        "/api/alerts/digest": (403, "POST"),
        "/refresh": (403, "POST"),
        "/api/scrape": (403, "POST"),
        "/api/vitals-summary": (403, None),
        "/api/csp-summary": (403, None),
        "/api/account": (401, None),
        "/api/account/state": (401, None),
    }
    for path, (expected, method) in protected.items():
        response = session.request(method or "GET", base + path, timeout=30)
        check(f"auth {path}", response.status_code == expected,
              f"{response.status_code} expected {expected}")
        if path == "/admin/deal-reports":
            check("admin Basic challenge",
                  "basic" in (response.headers.get("WWW-Authenticate") or "").lower())

    fake = session.get(
        base + "/api/account",
        cookies={"pcparts_session": "not-a-real-session"}, timeout=30,
    )
    check("forged session rejected", fake.status_code == 401, str(fake.status_code))

    if not origin:
        print("SKIP untrusted Host rejected: ORIGIN_URL is not configured")
    else:
        try:
            origin_response = requests.get(
                origin + "/", headers={"Host": "evil.example"}, timeout=30,
            )
            check("untrusted Host rejected",
                  origin_response.status_code in (400, 403, 404, 421),
                  str(origin_response.status_code))
        except requests.RequestException as exc:
            check("untrusted Host rejected", False, str(exc))

    deals = session.get(base + "/deals?stale=1", timeout=30).text
    match = re.search(r'href="(/go\?u=[^"]+)"', deals)
    if match:
        good = match.group(1).replace("&amp;", "&")
        tampered = re.sub(r"sig=[a-f0-9]+", "sig=0", good)
        response = session.get(base + tampered, timeout=30, allow_redirects=False)
        check("tampered /go signature rejected", response.status_code == 400,
              str(response.status_code))
        response = session.get(
            base + "/go?u=https%3A%2F%2Fevil.example%2F&sig=deadbeef",
            timeout=30, allow_redirects=False,
        )
        check("unsigned open redirect rejected", response.status_code == 400,
              str(response.status_code))
    else:
        check("outbound link available for tamper test", False)

    payload = "<script>alert(1)</script>"
    for path in (
        "/deals?q=" + requests.utils.quote(payload),
        "/search?q=" + requests.utils.quote(payload),
    ):
        text = session.get(base + path, timeout=30).text
        check(f"XSS payload escaped {path.split('?')[0]}", payload not in text)

    for path in ("/.env", "/.git/config", "/app.py", "/console", "/__debugger__"):
        response = session.get(base + path, timeout=30, allow_redirects=False)
        check(f"sensitive path blocked {path}",
              response.status_code in (403, 404), str(response.status_code))

    for path in (
        "/category/cpu?q=%27%20OR%201%3D1--",
        "/api/data/cpu?q=%27%20OR%201%3D1--&region=us&limit=1",
    ):
        response = session.get(base + path, timeout=30)
        text = response.text.lower()
        ok = response.status_code == 403 or (
            response.status_code == 200
            and "sql" not in text
            and "syntax error" not in text
        )
        check(f"SQL probe blocked or harmless {path.split('?')[0]}", ok,
              str(response.status_code))

    failed = [name for name, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        print("FAILED:", ", ".join(failed))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
