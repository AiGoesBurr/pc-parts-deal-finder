# Scraper API discovery with reverse-api-engineer

The project uses hand-maintained scrapers and public feeds rather than a
runtime browser-automation or scraping framework. When a source changes, we can
use [reverse-api-engineer](https://github.com/kalil0321/reverse-api-engineer)
(`rae`, MIT) locally to inspect the real browser traffic for a public page and
see whether a cleaner endpoint exists.

`rae` is a **developer tool only**:

- It is not a dependency in `requirements.txt`, the Docker image, or any
  scheduled workflow.
- The wrapper and target notes live in `scripts/reverse_api_discover.py`.
- Prefer the upstream package (`uvx --from reverse-api-engineer==0.20.0`) or
  pin a reviewed commit. Avoid installing arbitrary copies/forks.
- Captured HAR files, cookies, tokens and generated `.env` files must never be
  committed or pasted into issues/chat. Generated clients are model-written
  and need review before any code is ported into `scrapers/`.

## Quick start

`--list` shows the supported targets and the current findings. `--dry-run`
validates the local setup without opening a browser:

```bash
python scripts/reverse_api_discover.py --list
python scripts/reverse_api_discover.py passmark-cpu --dry-run
python scripts/reverse_api_discover.py microcenter --print-command
```

A real capture uses a public page with a browser and the configured
`reverse-api-engineer` SDK (see its setup documentation for model/auth
requirements). Write output to a temporary directory outside the repository if
you want to keep the working tree clean:

```bash
python scripts/reverse_api_discover.py techpowerup --output-dir "$TEMP/rae-techpowerup"
```

The script runs `agent --headless --no-interactive --json`, prints warnings and
the generated client path, and **does not execute** the generated client. Read
the generated client and its README, verify it against real data, then port only
the minimum request/parsing logic into a scraper with bounded reads, timeouts,
validation, and fixture tests.

Useful upstream helpers (run directly with `uvx --from reverse-api-engineer==0.20.0 reverse-api-engineer ...`):

- `list --search "<site>" --json` and `show <run_id> --json` to reuse captures.
- `run <run_id> --ls` / `run <run_id> --file ... --json -- <args>` to verify a client.
- `purge <run_id>` to remove a local capture after porting.

## Boundaries

1. Only capture pages you are allowed to access and follow each site's terms,
   robots policy, and rate limits.
2. Do not bypass logins, paywalls, CAPTCHAs, Cloudflare/bot challenges, or other
   access controls. If a site blocks automated requests, stop and report it;
   use an official/licensed API, a public feed, or the existing snapshot.
3. Prefer public official APIs, RSS/JSON feeds, and server-rendered public HTML
   over private internal endpoints.
4. Keep generated code out of production until it has tests and follows the
   project's fetch rules (`http_limits` byte caps, explicit timeouts, allowlisted
   hosts, fail-closed validation).

## Target findings (December 2026)

These are the results of inspecting the current public pages and browser
network traffic. They are documented so future changes start from facts rather
than guesswork.

| Target | What the browser shows | Decision for production |
| --- | --- | --- |
| **PCPartPicker** (`pcpartpicker` target) | The page re-renders rows through `POST https://pcpartpicker.com/qapi/product/category/`, which returns HTML inside JSON and requires Cloudflare-cleared session cookies, `X-CSRFToken`, and signed telemetry fields. | Do not automate the private `qapi` endpoint or bypass Cloudflare. Keep the public community mirror (`https://jonathanvusich.github.io/pcpartpicker-scraper/{region}/{part}`) and CSV/export importers. `scrapers/pcpp.py` now fetches mirror bodies with bounded reads and validates the data block; the `pcpartpicker` package is still used only for parsing/mapping. |
| **PassMark CPU** (`passmark-cpu` target) | Public server-rendered `#cputable` on `cpubenchmark.net/cpu-list/{intel,amd,other}` with columns Name, CPU Mark, Rank, CPU Value, Price (USD). No private JSON API needed. | Keep public HTML scraping; parse the table and retry transient fetch errors. |
| **PassMark GPU** (`passmark-gpu` target) | Public `<ul class="chartlist"> <li>` rows with `.prdname`, `.count`, `.price-neww`, `.index` across high/mid/low/common tier pages. | Parse the structured chart list (with a legacy line fallback) and keep fail-on-incomplete-source behavior. |
| **TechPowerUp** (`techpowerup` target) | Plain HTTP clients get TechPowerUp's "Automated bot check in progress" page. A real browser shows the popular-CPU table, but the site sells database licensing with REST/MCP access. | Do not bypass the bot check. Detect the challenge, report it clearly, and preserve/merge the bundled `datasets/cpu_cores.json` snapshot. Update the snapshot through a licensed API or a reviewed manual import. |
| **Micro Center** (`microcenter` target) | Deal grid is server-rendered HTML: `li.product_wrapper` cards with `a.productClickItemV2[data-name][data-price][data-category]`, `.pDescription .h2 a`, `[itemprop="price"]`, `.standardDiscount strike`, `.availabilityTrunc` and `.highlight`. No private product JSON API was observed. | Keep direct-page attempt first, detect Cloudflare challenge pages clearly, and fall back to the public Slickdeals RSS search. The parser now also uses the `data-*` attributes as fallbacks. |
| **Slickdeals / deal feeds** (`slickdeals` target) | Slickdeals public RSS search (`/newsearch.php?...&rss=1`) works without auth. The HTML search page is a Nuxt app with internal `/web-api/*` references and ad/analytics traffic; those internal endpoints are not public/stable. Newegg Shell Shocker exposes public JSON at `https://www.newegg.com/api/Common/TomorrowShellShocker`. | Keep Slickdeals RSS, Newegg Shell Shocker JSON, TechBargains/DealNews/Ben's Bargains RSS, and Reddit OAuth as the feed paths. All feed reads now use bounded response sizes. |
| **Newegg product search** | The public AI-skill product-search endpoint (`apis.newegg.com/ex-mcp/endpoint/product-search`) returns current listing titles and prices for matching searches, alongside the existing build-quote integration. Its `ext-pc-builder` companion (`search_3`, subcategory `343`) lists in-stock DIY CPU item numbers without prices. | `scripts/update_catalog_prices.py` is a maintainer script: CPUs use a bounded pool of category search pages matched by canonical model key (with stale unmatched overrides pruned to fresh PassMark fallback prices), GPUs use targeted lookups, and memory/storage/PSU/motherboard/case use a bounded pool with strict brand + contiguous-model-token + spec matching, skipping ambiguous/unmatched rows and price jumps. Unmatched rows keep curated values; comprehensive all-SKU pricing still belongs in a retailer affiliate feed (`RETAILER_FEED_URLS`). |

## When a source breaks

1. Run `python scripts/reverse_api_discover.py --list`, then the target's
   `--dry-run` and, if appropriate, a capture into a temp directory.
2. Compare the generated report with the parser and fixtures in `scrapers/` or
   `app.py`.
3. If the new endpoint is public and stable, add a small adapter with bounded
   reads, timeout/retry behavior, validation, and fixture tests.
4. If the site blocks automated access or the endpoint is private, leave the
   source disabled/fallback-based and document the blocker in this file.
5. Never commit captured traffic, cookies, tokens, or generated credentials.
