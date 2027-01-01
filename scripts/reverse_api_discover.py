"""Developer helper for source discovery with reverse-api-engineer.

This is a dev-only wrapper around the upstream MIT-licensed
``reverse-api-engineer`` CLI (https://github.com/kalil0321/reverse-api-engineer).
It records how a public page loads, asks the configured agent which requests
power it, and writes a generated client for manual review. Nothing from this
script runs in the production scraper, Docker image, or scheduled workflow.

Usage:
    python scripts/reverse_api_discover.py --list
    python scripts/reverse_api_discover.py passmark-cpu --dry-run
    python scripts/reverse_api_discover.py microcenter --print-command
    python scripts/reverse_api_discover.py techpowerup --output-dir "$TEMP/rae-runs"

Safety:
    * Only capture public pages. Respect each site's terms and robots policy.
    * Do not bypass bot checks, logins, or paywalls; stop and report them.
    * Captures may contain cookies/tokens. Never commit them or paste them into
      issues/chat; avoid opening the HAR unless needed; purge runs afterward.
    * Review and adapt a generated client before porting it into ``scrapers/``.
    * Keep reverse-api-engineer as a local tool; do not add it to the app's
      hash-pinned production requirements.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys

DEFAULT_TOOL = (
    "uvx", "--from", "reverse-api-engineer==0.20.0",
    "reverse-api-engineer",
)
SUBPROCESS_TIMEOUT = 1800
SAFE_ENV_KEYS = {
    "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "COMSPEC", "TEMP", "TMP",
    "APPDATA", "LOCALAPPDATA", "LANG", "LC_ALL", "TERM", "PYTHONIOENCODING",
    "VIRTUAL_ENV", "CONDA_PREFIX",
}
SAFE_ENV_PREFIXES = (
    "UV_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "GOOGLE_API_KEY",
    "AZURE_OPENAI_", "OLLAMA_", "REVERSE_API_",
)


def _tool_env():
    """Pass only tool-runtime and model-auth variables, not unrelated tokens."""
    env = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper in SAFE_ENV_KEYS or any(upper.startswith(prefix) for prefix in SAFE_ENV_PREFIXES):
            env[key] = value
    return env


def _repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _is_inside_repo(path):
    try:
        root = os.path.realpath(_repo_root())
        candidate = os.path.realpath(os.path.abspath(path))
        return os.path.commonpath([root, candidate]) == root
    except (OSError, ValueError):
        return True

TARGETS = {
    "pcpartpicker": {
        "url": "https://pcpartpicker.com/products/memory/",
        "prompt": (
            "Capture the public memory product table and any XHR/JSON endpoints "
            "that power filtering or pagination (name, specs, price, product URL). "
            "Report request format, required session/anti-bot checks, and stop if "
            "access is blocked. Do not bypass challenges or create an account."
        ),
        "finding": (
            "Observed POST /qapi/product/category/ returns HTML rows inside JSON "
            "but requires Cloudflare-cleared session cookies, X-CSRFToken, and "
            "signed telemetry; the public mirror + CSV importers remain the "
            "supported scraping path."
        ),
    },
    "passmark-cpu": {
        "url": "https://www.cpubenchmark.net/cpu-list/intel",
        "prompt": (
            "Capture the public PassMark CPU list fields (name, CPU mark, rank, "
            "value, price) and report any JSON or pagination/filter endpoints. "
            "Prefer the server-rendered table when no public API exists."
        ),
        "finding": (
            "Public HTML table #cputable with 5 columns and per-brand pages "
            "(intel, amd, other); no private JSON API is needed."
        ),
    },
    "passmark-gpu": {
        "url": "https://www.videocardbenchmark.net/high_end_gpus.html",
        "prompt": (
            "Capture the public PassMark GPU chart rows (name, G3D mark, price, "
            "relative percent) and report any JSON or chart data endpoint."
        ),
        "finding": (
            "Public HTML <ul class=\"chartlist\"> rows with .prdname/.count/"
            ".price-neww/.index spans across high/mid/low/common tier pages."
        ),
    },
    "techpowerup": {
        "url": "https://www.techpowerup.com/cpu-specs/",
        "prompt": (
            "Capture the public CPU specs table fields (name, cores/threads, "
            "socket, TDP) and report any search/filter/pagination endpoints. "
            "Stop and report if an automated bot check or challenge blocks you."
        ),
        "finding": (
            "Plain HTTP requests receive the site's 'Automated bot check in "
            "progress' page. A real browser shows the popular-CPU table, but the "
            "site offers database licensing/REST/MCP access; do not bypass the "
            "check. Keep and merge the bundled snapshot unless licensed access "
            "is configured."
        ),
    },
    "microcenter": {
        "url": "https://www.microcenter.com/search/search_results.aspx?fq=Micro+Center+Deals:Top+Deals",
        "prompt": (
            "Capture the public product cards on this deal grid (name, price, "
            "original price, category, link, stock, image) and report any JSON or "
            "XHR endpoints. Stop and report Cloudflare/bot-check behavior."
        ),
        "finding": (
            "Server-rendered HTML cards (li.product_wrapper, a.productClickItemV2 "
            "with data-name/data-price/data-category, itemprop=price, "
            ".standardDiscount strike). No private product JSON API was observed; "
            "plain HTTP requests are blocked by Cloudflare, so production falls "
            "back to the public Slickdeals RSS search."
        ),
    },
    "slickdeals": {
        "url": "https://slickdeals.net/search?q=newegg&sort=relevance",
        "prompt": (
            "Capture the public search result data (title, link, price, merchant, "
            "post date) and compare server-rendered data with the public RSS "
            "search endpoint. Report any public API; ignore ad/analytics calls "
            "and do not attempt login or anti-bot bypass."
        ),
        "finding": (
            "Public RSS search (/newsearch.php?...&rss=1) works without auth and "
            "is what production uses. The HTML search page is a Nuxt app with "
            "internal /web-api/* references and ad/analytics traffic; internal "
            "web-api endpoints are not used."
        ),
    },
}


def _tool_parts(value=None):
    if value is None:
        return list(DEFAULT_TOOL)
    if isinstance(value, (list, tuple)):
        return list(value)
    return shlex.split(str(value), posix=(os.name != "nt"))


def build_command(target, *, dry_run=False, output_dir=None, tool=None):
    """Return the argv list for one reverse-api-engineer discovery run."""
    spec = TARGETS[target]
    argv = _tool_parts(tool) + [
        "agent",
        "-p", spec["prompt"],
        "-u", spec["url"],
        "--headless",
        "--no-interactive",
        "--json",
    ]
    if dry_run:
        argv.append("--dry-run")
    if output_dir:
        argv.extend(["-o", str(output_dir)])
    return argv


def format_command(argv):
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def _print_targets():
    for name, spec in TARGETS.items():
        print(f"{name}: {spec['url']}")
        print(f"  finding: {spec['finding']}")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Run upstream reverse-api-engineer for a supported source.",
    )
    parser.add_argument("target", nargs="?", choices=sorted(TARGETS))
    parser.add_argument("--list", action="store_true", help="list targets and findings")
    parser.add_argument("--dry-run", action="store_true",
                        help="validate tool/config/URL without opening a browser")
    parser.add_argument("--output-dir", help="directory for the generated capture/client")
    parser.add_argument("--tool", help="override the uvx command prefix")
    parser.add_argument("--allow-in-repo-output", action="store_true",
                        help="allow output inside the repository (not recommended)")
    parser.add_argument("--print-command", action="store_true",
                        help="print the command without running it")
    args = parser.parse_args(argv)

    if args.list:
        _print_targets()
        return 0
    if not args.target:
        parser.error("choose a target or pass --list")
    if (args.output_dir and not args.allow_in_repo_output
            and _is_inside_repo(args.output_dir)):
        parser.error(
            "output directory must be outside the repository; use a temp dir "
            "or pass --allow-in-repo-output"
        )

    command = build_command(
        args.target,
        dry_run=args.dry_run,
        output_dir=args.output_dir,
        tool=args.tool,
    )
    if args.print_command:
        print(format_command(command))
        return 0
    if shutil.which(command[0]) is None:
        print(
            f"'{command[0]}' was not found. Install uv, or pass --tool with a "
            "reverse-api-engineer command (upstream package recommended).",
            file=sys.stderr,
        )
        return 2
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=_tool_env(), timeout=SUBPROCESS_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        print(
            f"reverse-api-engineer timed out after {SUBPROCESS_TIMEOUT}s",
            file=sys.stderr,
        )
        return 124
    except OSError as exc:
        print(f"could not run reverse-api-engineer: {exc}", file=sys.stderr)
        return 2
    if result.stdout:
        print(result.stdout.rstrip())
    if result.stderr:
        print(result.stderr.rstrip(), file=sys.stderr)
    if result.returncode == 0 and result.stdout.strip():
        try:
            payload = json.loads(result.stdout)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            if payload.get("script_path"):
                print(
                    "Generated client:", payload["script_path"],
                    "\nReview it before running or porting; never commit captures."
                )
            for warning in payload.get("warnings") or []:
                print("warning:", warning.get("message") or warning)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
