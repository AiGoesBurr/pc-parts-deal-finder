"""Upload and route the optional Cloudflare edge-cache Worker.

Prerequisites:
  CLOUDFLARE_API_TOKEN  a token with Workers Scripts:Edit and Workers Routes:Edit
  CLOUDFLARE_ACCOUNT_ID
  CLOUDFLARE_ZONE_ID    the zone that serves the site
  EDGE_CACHE_HOST       hostname, for example pc-parts-an-deals.foo

Run:
  python scripts/deploy_edge_cache_worker.py
  python scripts/deploy_edge_cache_worker.py --test-route
  python scripts/deploy_edge_cache_worker.py --remove-route
"""

import argparse
import json
import mimetypes
import os
import sys
import urllib.error
import urllib.request

API = "https://api.cloudflare.com/client/v4"
SCRIPT_NAME = "pcparts-edge-cache"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKER = os.path.join(ROOT, "cloudflare", "edge-cache-worker.js")


def _request(method, path, token, data=None, content_type="application/json"):
    request = urllib.request.Request(
        API + path,
        data=data,
        method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": content_type},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        print("HTTP", exc.code)
        print(exc.read().decode()[:4000])
        raise SystemExit(1)


def upload(token, account):
    with open(WORKER, "rb") as handle:
        script = handle.read()
    boundary = "----pcparts-edge-" + os.urandom(8).hex()
    metadata = json.dumps({
        "main_module": "edge-cache-worker.js",
        "compatibility_date": "2026-01-01",
    }).encode()
    body = b"".join([
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"metadata\"\r\n"
        f"Content-Type: application/json\r\n\r\n".encode(),
        metadata,
        f"\r\n--{boundary}\r\nContent-Disposition: form-data; "
        f"name=\"edge-cache-worker.js\"; filename=\"edge-cache-worker.js\"\r\n"
        f"Content-Type: application/javascript+module\r\n\r\n".encode(),
        script,
        f"\r\n--{boundary}--\r\n".encode(),
    ])
    return _request(
        "PUT", f"/accounts/{account}/workers/scripts/{SCRIPT_NAME}", token,
        data=body, content_type=f"multipart/form-data; boundary={boundary}",
    )


def upsert_route(token, zone, host, test=False):
    """Create the route, or update it in place when the pattern already exists."""
    pattern = f"{host}/edge-worker-test/*" if test else f"{host}/*"
    payload = json.dumps({
        "pattern": pattern,
        "script": SCRIPT_NAME,
    }).encode()
    routes = list_routes(token, zone).get("result") or []
    existing = next(
        (route for route in routes if route.get("pattern") == pattern), None,
    )
    if existing and existing.get("id"):
        return _request(
            "PUT", f"/zones/{zone}/workers/routes/{existing['id']}",
            token, payload,
        )
    return _request("POST", f"/zones/{zone}/workers/routes", token, payload)


def create_route(token, zone, host, test=False):
    return upsert_route(token, zone, host, test=test)


def list_routes(token, zone):
    return _request("GET", f"/zones/{zone}/workers/routes", token)


def remove_routes(token, zone, host):
    routes = list_routes(token, zone).get("result") or []
    ok = True
    for route in routes:
        pattern = route.get("pattern") or ""
        if route.get("script") == SCRIPT_NAME or pattern.startswith(host + "/edge-worker-test"):
            result = _request("DELETE", f"/zones/{zone}/workers/routes/{route['id']}", token)
            if not result.get("success"):
                print("Route removal failed:", result.get("errors"))
                ok = False
                continue
            print("Removed route", pattern)
    return ok


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--test-route", action="store_true")
    parser.add_argument("--remove-route", action="store_true")
    args = parser.parse_args()
    token = os.environ.get("CLOUDFLARE_API_TOKEN")
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
    zone = os.environ.get("CLOUDFLARE_ZONE_ID")
    host = os.environ.get("EDGE_CACHE_HOST")
    if not all((token, account, zone, host)):
        print("Set CLOUDFLARE_API_TOKEN, CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_ZONE_ID and EDGE_CACHE_HOST")
        return 2
    if args.remove_route:
        return 0 if remove_routes(token, zone, host) else 1
    result = upload(token, account)
    print("Uploaded", SCRIPT_NAME, "success=", result.get("success"))
    if not result.get("success"):
        print("Worker upload failed:", result.get("errors"))
        return 1
    result = upsert_route(token, zone, host, test=args.test_route)
    print(json.dumps(result, indent=2)[:2000])
    if not result.get("success"):
        print("Worker route update failed:", result.get("errors"))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
