# PC Parts Deal Finder

A small Flask app that aggregates PC part prices and benchmarks, ranks them by
value, and lists filtered PC hardware deals.

## Sources

- **PassMark CPU Benchmarks** (cpubenchmark.net) - CPU Mark and CPU prices.
- **PassMark Video Card Benchmarks** (videocardbenchmark.net) - G3D Mark and prices.
- **PCPartPicker** (via a community mirror) - part prices and specs. The mirror
  snapshot is dated December 2020; newer memory, motherboard, storage and PSU
  rows are manual imports, and CPU/GPU table exports provide current price
  overrides. Treat mirror-only rows in the older categories as historical
  prices.
- **Newegg** (newegg.com) - current US prices for CPUs, GPUs, memory,
  motherboards, cases, PSUs, internal drives and external drives from product
  CSV exports.
- **TechPowerUp CPU Specs** - bundled core/thread/socket snapshot
  (`datasets/cpu_cores.json`). Live refresh detects TechPowerUp's automated
  bot-check page and merges any verified rows into the snapshot instead of
  bypassing the check or shrinking the dataset.
- **Slickdeals / TechBargains / DealNews / Ben's Bargains / r/buildapcsales** -
  public US deal feeds, filtered to PC hardware. Reddit is fetched through an
  app-only OAuth token when `REDDIT_CLIENT_ID` and `REDDIT_CLIENT_SECRET` are
  set; anonymous Reddit JSON is blocked from most cloud hosts.
- **Newegg Shell Shocker / Micro Center Top Deals** - direct retailer deal pages
  with current prices, original prices and sale badges. Newegg uses its public
  Shell Shocker JSON; Micro Center tries its deal pages and falls back to the
  matching Slickdeals RSS search when Cloudflare blocks direct access, without
  breaking the rest of the feed.
- **ECB daily rates** - currency conversion for non-USD regions.

## Run

```bash
pip install --require-hashes -r requirements.txt
pip install --require-hashes -r requirements-push.txt
pip install --no-deps -r pcpartpicker-no-deps.txt
python app.py
```

`requirements.txt` is a hash-pinned lock generated from `requirements.in`.
Regenerate it after changing direct dependencies:

```bash
pip-compile --generate-hashes --output-file=requirements.txt requirements.in
```

For development tools, install the runtime lock first and then the dev file:

```bash
pip install --require-hashes -r requirements.txt
pip install --require-hashes -r requirements-push.txt
pip install -r requirements-dev.txt
```

`pcpartpicker-no-deps.txt` is installed with `--no-deps` because the PCPartPicker
client pins an old, vulnerable `aiohttp`; the app uses the current `aiohttp`
from the runtime lock instead. The file is deliberately not named
`requirements*.txt` so dependency scanners do not follow that stale metadata
and report versions that are never installed.

Create a local `.env` from `.env.example`. `python-dotenv` loads it at startup;
the file is gitignored. Upstash Redis REST credentials (`UPSTASH_REDIS_REST_URL`
and `UPSTASH_REDIS_REST_TOKEN`) are used through `lib/redis.py` for persistent
email-alert storage.

Then open http://127.0.0.1:5000.

On first run the app scrapes all sources (may take a few minutes) and caches the
result. The GitHub Actions workflow refreshes the configured `REGIONS` (default
`us,uk,ca,au,de`) and commits gzipped part snapshots plus a compact gzipped price
history. A fresh deploy therefore starts with data instead of scraping on the
first visitor. Regions without a committed snapshot are labelled in the selector
and are gathered on demand; the page says so rather than showing US prices in
another currency.

### Discovering a source API

When a public source changes, the optional developer wrapper
`scripts/reverse_api_discover.py` runs the upstream MIT-licensed
[`reverse-api-engineer`](https://github.com/kalil0321/reverse-api-engineer) CLI
against the documented targets (PCPartPicker, PassMark, TechPowerUp, Micro
Center and Slickdeals) without adding it to production dependencies:

```bash
python scripts/reverse_api_discover.py --list
python scripts/reverse_api_discover.py passmark-cpu --dry-run
```

See [`docs/SCRAPER_DISCOVERY.md`](docs/SCRAPER_DISCOVERY.md) for the endpoint
findings, safety rules (public pages only; never bypass bot checks or commit
captures/cookies/tokens), and how to port a reviewed client into `scrapers/`.
The wrapper uses `uvx --from reverse-api-engineer==0.20.0` and only generates
captures/clients for manual review; the app itself still uses the bounded,
fixture-tested scrapers and public feeds.

The price history file keeps up to 365 daily snapshots and is loaded from either
`price_history_{region}.json` or the committed `.json.gz` snapshot, whichever is
newer.

Regional pages use path prefixes rather than query strings: `/uk/...`,
`/ca/...`, `/au/...`, `/de/...`, etc. Indexable pages have a self-canonical URL
plus `hreflang` alternates for the regions that have a committed snapshot, with
`x-default` pointing at the US page. The locale codes describe the page language
and target market (for example `en-DE`), not a translation. Old `?region=uk`
links redirect to the path URL, and region pages that have no local data are
marked `noindex` rather than being indexed as empty duplicates.

The manual refresh button is disabled by default. To show it on a private
instance, set `ENABLE_REFRESH=1`. `/refresh` and `/api/scrape` also require
`SCRAPE_TOKEN` in production.

Email alerts are opt-in. Set `ALERTS_ENABLED=1`, `RESEND_API_KEY`,
`ALERT_FROM_EMAIL`, `ALERT_BASE_URL`, and Upstash credentials; add the
`ALERT_CRON_TOKEN` secret to the `Price alerts` workflow and the weekly
`Weekly price digest` workflow. Without those values the part pages keep the
local watchlist CTA and do not collect email addresses. Confirmation and alert
emails include a manage link; the weekly digest sends at most one summary per
address per week.

### Email deliverability

- Verify the sending subdomain in Resend before enabling alerts. The expected
  records are an SPF TXT record on `send.<mail-domain>`, the Resend DKIM TXT
  record on `resend._domainkey.<mail-domain>`, and the Amazon SES feedback MX.
- Add a DMARC record on `_dmarc.<mail-domain>` (start with `p=none` and a
  reporting address, then tighten to `quarantine`).
- Set `RESEND_WEBHOOK_SECRET` and point a Resend webhook at
  `/api/resend-webhook`. Hard bounces and complaints are signature-verified and
  suppress the address from future alerts.
- Monitor the Resend dashboard for bounces and complaints; the application
  removes suppressed addresses from the alert store.

## Operations and observability

- Deal snapshots are mirrored to Upstash (`pcparts:deals:<region>`) when it is
  configured, so a new Render container loads the last successful feed instead
  of showing an empty deals page until the first refresh completes.
- Newegg Shell Shocker and Micro Center Top Deals use their direct endpoints
  first. If a retailer blocks the host, the refresh falls back to the matching
  Slickdeals search and labels the source note as a Slickdeals feed.
- Reddit requires an app-only OAuth token for reliable cloud access. Create a
  script app at <https://www.reddit.com/prefs/apps>, then set
  `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET` and optionally
  `REDDIT_USER_AGENT`. Without credentials the Reddit source is omitted from
  source health instead of showing a permanent anonymous-access failure.
- `/status` is a public reliability summary for part data, the deal snapshot
  and per-source freshness. `/sources` shows the same source health with more
  detail.
- `/api/deal-reports` is a token-protected moderation queue (`X-Deal-Link-Token`
  with `DEAL_LINK_TOKEN` or `ALERT_CRON_TOKEN`). Users submit reports through
  the Report action on deal cards.
- `/api/insights` returns aggregate outbound-click and zero-result-search
  counters. It accepts `X-Insights-Token` using `RUM_TOKEN`,
  `CSP_REPORT_TOKEN`, or `DEAL_LINK_TOKEN`. Set `AMAZON_ASSOCIATE_TAG` to add an
  Amazon Associates tag to outbound Amazon links, and `GO_LINK_SECRET` to keep
  first-party `/go` redirect signatures stable across restarts.
- Every HTML page loads Google Tag Manager container `GTM-56GPPMV3`
  immediately after `<head>`. The CSP allowlist includes the GTM, Google
  Analytics and Google Ads endpoints used by the container. The privacy page
  documents the analytics cookies separately from the advertising consent gate.
- `/version` reports the app version, deploy commit, region, start time, uptime
  and the last deal-feed update time.
- `/health` includes CSP report counts, recent deal-link health, server p50/p95/p99
  response times and browser LCP/CLS/FCP/TTFB p75 values.
- Browsers send Core Web Vitals with `navigator.sendBeacon` to `/api/vitals`.
  The summary is token-protected at `/api/vitals-summary`.
- Set `CSP_REPORT_TOKEN`, `RUM_TOKEN`, `DEAL_LINK_TOKEN` and `SITE_URL`, then
  add matching GitHub Actions secrets/variables. `SITE_URL` is the canonical
  public origin used for `.onrender.com` requests, sitemap/robots URLs and email
  links; `ALERT_BASE_URL` remains a fallback. The CSP, observability and
  deal-link workflows skip cleanly when their token is missing.
- The weekly deal-link workflow checks 40 links per run. Only 404/410 responses
  and three consecutive connection failures hide a deal; retailer bot blocks
  are recorded as blocked and never hide a listing.
- Deals whose price jumps more than 3x between snapshots, or whose "was" price
  implies an implausible discount, are dropped instead of shown as a bargain.

## Trust, retention and distribution

- **Price verification:** `deal_verify.py` samples direct retailer pages, extracts a product price from JSON-LD/meta tags and marks a deal suspect when the live price is materially higher than the listed price. Run it with `POST /api/deal-prices/check` (`X-Deal-Link-Token`), or let `.github/workflows/deal-prices.yml` do it daily. Deal cards show when the price was verified.
- **Buy/wait signals:** part pages and deal cards compare the current estimate with the recorded 90-day low and label it near the low, typical, or above the low.
- **Stale deals:** `/deals` hides listings older than six days by default. Use the `Show stale deals` toggle to include them.
- **Optional accounts:** `/account` uses email magic links (no passwords). Watchlist targets, saved builds and the selected region sync through `/api/account/state`. Sessions are hashed server-side and stored in an HttpOnly, SameSite cookie. Configure `RESEND_API_KEY` and `ALERT_FROM_EMAIL`.
- **Moderation:** `/admin/deal-reports` is HTTP Basic protected. Set `MODERATION_USER` and `MODERATION_PASSWORD`. Reports can be resolved, hidden, or turned into persistent title filters.
- **Source health:** `.github/workflows/source-health.yml` opens a GitHub issue when a source has not succeeded for 48 hours or the deal snapshot is over 24 hours old.
- **RSS and newsletter:** `/deals.rss` is a public feed. `/newsletter` is double opt-in; `.github/workflows/newsletter.yml` sends the weekly summary with one-click unsubscribe. Both use the existing Resend/Upstash stack.
- **Programmatic SEO:** `/price-history/<cat>/<slug>`, `/compare/<cat>/<a>/vs/<b>`, and `/cheapest/<cat>` have canonical URLs and are included in `/sitemap-seo.xml`. Thin pages without enough price history are marked noindex. The part sitemap is capped at the top 100 parts per category per region; remaining part pages stay reachable but are marked noindex.
- **Retailer feeds/APIs:** set `RETAILER_FEED_URLS` for JSON/CSV affiliate feeds and/or `BESTBUY_API_KEY` for the Best Buy Products API. Feed rows still pass through the same PC-only filters and category checks as scraped deals.
- **Monetization:** `AMAZON_ASSOCIATE_TAG` adds an Amazon tag; `AFFILIATE_PARAMS` adds query parameters for other networks. `/api/insights/revenue` estimates revenue from aggregate outbound clicks using `AFFILIATE_EPC`. `SPONSORED_DEAL_*` renders a clearly labeled paid placement on `/deals`.
- **Browser push:** `/notifications` enables Web Push when `VAPID_PUBLIC_KEY` and `VAPID_PRIVATE_KEY` are set. Generate keys with `python scripts/generate_vapid_keys.py`; `.github/workflows/push.yml` sends the weekly notification. Install `requirements-push.txt` in the Docker image.
- **Live Newegg quote:** set `NEWEGG_LIVE_QUOTE=1` to enable an optional, non-blocking price check on `/build`. It matches the selected CPU/GPU/parts against Newegg listings, shows current prices, stock where Newegg reports it, and direct item links. Results are cached for 30 minutes, failures stay silent, and the catalog price database is never modified. Disable the variable to remove the feature.
- **Edge cache:** `cloudflare/edge-cache-worker.js` caches deal, category and part HTML for 15 minutes and rewrites the CSP nonce on every response so cached pages keep working. Live status pages stay at 5 minutes, and pages that do not change with the deal data (`/build`, `/guide`, `/about`, etc.) stay cached for 1 hour. Cloudflare cache rules also cache images for 7 days, build-calculator JSON for 30 minutes, category JSON for 15 minutes, and sitemaps/RSS for 6 hours. Smart Tiered Cache is enabled. The Worker is deployed with `scripts/deploy_edge_cache_worker.py`; the zone must be proxied (orange cloud). Account pages bypass the HTML cache.
- **Bot filtering:** Cloudflare's managed Block AI Bots rule is enabled, plus a custom rule for `meta-externalagent`; Googlebot/Bingbot and the `pcparts-site-health` checker remain allowed. The daily health check is `scripts/site_health.py --smoke`; run `--all --head` manually against the local origin for a full crawl.
- **Local origin:** `serve.py` runs the Flask app under Waitress on `127.0.0.1:5000` and writes a rotating log to `logs/app.log`. Install `requirements-local.txt` once, and launch it with `scripts/run_local_origin.cmd`; the Docker/Render image continues to use gunicorn.

## Tests

```bash
py -3.11 -m pytest -q
cd e2e && npm ci && npx playwright install chromium firefox webkit && npx playwright test --grep-invert "visual baseline"
py -3.11 scripts/site_health.py --base-url http://127.0.0.1:5000 --smoke
py -3.11 scripts/site_health.py --base-url http://127.0.0.1:5000 --all --head
```

Visual baselines are Windows-specific (`*-chromium-win32.png`). On Windows run
the full suite (or `npx playwright test tests/visual.spec.js --project=chromium`);
elsewhere exclude the visual baseline tests as shown above. The Playwright suite
covers desktop, mobile, Firefox and WebKit flows, price history, compare/build/
PWA/API-failure states, and axe scans. The scheduled workflows also run k6 load
thresholds, desktop and mobile Lighthouse budgets, and a full sitemap/internal-
link health check.

## Adding current parts

The PCPartPicker mirror is a 2020 snapshot. Add current storage and PSU rows by
editing the template or importing a PCPartPicker CSV export:

```bash
python scripts/import_modern_parts.py modern_storage.template.csv
python scripts/import_modern_parts.py modern_psu.template.csv --refresh-prices
```

The example rows in the templates are skipped. `--refresh-prices` updates
existing storage rows by name plus capacity, and PSU rows by name plus wattage;
without it, new rows are appended. Imported rows are written to
`datasets/modern_parts.json` and merged into the cache on the next scrape. The
PSU template has an `atx_version` column: `3.0` or `3.1` satisfies the front-page
ATX 3.x floor even when the model family is not in the allowlist. The same
command still accepts the memory and motherboard templates and PCPartPicker
exports.

Newegg product exports (`Name, Price, Rating, Promo, Link`) can be imported
directly. The importer recognizes CPU, memory, storage, motherboard, GPU, case,
PSU and external-drive files, skips used/refurbished listings, applies CPU/GPU
prices to the benchmark rows, and only updates the US cache:

```bash
python scripts/import_newegg.py "path/to/newegg_*.csv"
```

Keep the descriptive filenames produced by the userscript (for example
`newegg_desktop-memory_...csv`); the category is taken from the filename.
CPU/GPU overrides are stored as `cpu_prices`/`gpu_prices` in
`datasets/modern_parts.json` and re-applied on every scrape.

For browser collection, install `scripts/newegg_exporter.user.js` in
Tampermonkey. It collects pages into one batch, supports "Collect all pages"
pagination, and downloads a single uniquely named CSV, so there is nothing to
rename before importing.

### Refreshing current catalog prices

`scripts/update_catalog_prices.py` refreshes `datasets/modern_parts.json` from
Newegg product-search listings (the same public endpoint used by the build
calculator):

- **CPU:** fetches a bounded pool of current Newegg CPU listings, matches by
  canonical model key (rejecting prebuilts, laptops and wrong variants), updates
  matching Newegg overrides, and prunes stale unmatched CPU overrides so the
  freshly scraped PassMark price is shown instead of an old retail quote.
- **GPU:** updates current eligible desktop overrides, replacing stale
  Newegg/PCPartPicker overrides for matched models and skipping ambiguous VRAM
  variants.
- **Memory, storage, PSU, motherboard, case:** fetches a bounded pool of current
  listings for category/brand queries and strictly matches eligible curated
  rows by brand, contiguous model tokens, capacity/DDR/speed/CAS, interface/
  form factor, wattage/efficiency, socket or case form factor before updating
  the row price, derived metrics, `price_source` and `price_updated`.

It runs in dry-run mode by default, skips unmatched models and implausible
price jumps, and leaves unmatched rows untouched:

```bash
python scripts/update_catalog_prices.py
python scripts/update_catalog_prices.py --apply
python scripts/refresh_data.py --publish
```

Use `--categories memory,storage` to limit a run, `--pages` to widen the listing
pool, and `--report` to write a JSON summary. CPUs without a current Newegg
listing fall back to the fresh PassMark scrape (with `price_updated` set per
scrape); other rows without a current Newegg listing remain on their curated/
manual values. For comprehensive catalog-wide pricing across all SKUs, configure
a retailer affiliate feed (`RETAILER_FEED_URLS`).

### Newegg affiliate product feed

The public AI-skill endpoints above are fine for a per-build quote, but they are
not a catalog-wide price feed. For that, use Newegg's affiliate program:

1. Apply at <https://www.newegg.com/affiliate>. Newegg runs the program through
   Rakuten LinkShare (merchant ID `44583` for Newegg.com). Approval requires a
   live website, so apply with `https://pc-parts-an-deals.foo`.
2. After approval, open the Rakuten Advertising dashboard. It provides the
   affiliate/site ID, tracked deep links, and the Newegg product catalog feed
   that Newegg says is updated multiple times daily. If your account has API
   access, Rakuten's Core API also exposes product search
   (`/productsearch/1.0`); use the API token from Account > Web Services.
3. Export or sync that feed into a small table with at least
   `sku, title, price, availability, image_url, product_url, updated_at`.
4. Join it to our catalog by model/SKU and use the tracked product URL for the
   Buy link. Keep our snapshot/history data as the fallback when a SKU is
   missing from the feed.
5. Normalize the rows into the JSON/CSV shape accepted by
   `RETAILER_FEED_URLS` (or add a Rakuten adapter), then let the normal
   PC-only filters and category checks run. Do not make the feed overwrite
   benchmark-only rows.

Newegg's seller API at <https://developer.newegg.com/> is for Marketplace
sellers managing their own inventory and orders; it is not an affiliate price
feed. The affiliate feed is the correct source for catalog-wide retail pricing.

### PCPartPicker table exports

Update `scripts/pcpp_scraper.user.js` in Tampermonkey. It works the same way:
collect the current table, use "Collect all pages" for pagination, dedupe rows,
and download one uniquely named file such as
`pcpartpicker_memory_20261128123000_250rows.csv`.

PCPartPicker paginates with `#page=2`, `#page=3`, etc. and has no "Next" link.
The exporter advances the hash, waits for the table to update, and repeats. It
also removes the empty checkbox column and hidden spec labels, so cells come out
as `8`, `4.7 GHz`, `Zen 5`, `$369.99` instead of `Core Count8`, etc. Batches
created by the previous version are cleaned automatically when the script
loads. Import supported tables with:

```bash
python scripts/import_modern_parts.py "path/to/pcpartpicker_*.csv"
```

CPU and GPU tables are imported with:

```bash
python scripts/import_pcpp.py "path/to/pcpartpicker_cpu_*.csv"
python scripts/import_pcpp.py "path/to/pcpartpicker_video-card_*.csv"
```

CPU prices are matched to PassMark rows by model, and GPU prices by chipset and
VRAM. Both merge with the Newegg overrides; the lower current price wins.
Memory, storage, PSU, motherboard and case tables use:

```bash
python scripts/import_modern_parts.py "path/to/pcpartpicker_memory_*.csv" --refresh-prices
```

Use `--refresh-prices` when re-importing so existing rows are updated instead of
skipped.

Old exports captured the empty checkbox column, hidden spec labels and “Add”
button text. Repair them with:

```bash
python scripts/clean_pcpp_csv.py "path/to/pcpartpicker_*.csv"
```

### Automatic CSV import

Leave the watcher running and new exports import themselves:

```bash
python scripts/watch_newegg_downloads.py
```

It watches `~/Downloads` for `newegg_*.csv`, `pcpartpicker_*.csv` and
`images_*.csv`. Newegg files go through `import_newegg.py`; PCPartPicker CPU and
GPU tables through `import_pcpp.py`; PCPartPicker memory, storage, PSU,
motherboard and case tables through `import_modern_parts.py --refresh-prices`.
Image CSVs from the Tampermonkey collector download candidates through
`collect_images.py` into `data/image_candidates/oneclick/`. Unsupported PCPartPicker
categories (such as monitors and peripherals) are moved to
`Downloads/pcpartpicker-failed` rather than being imported as the wrong type.
Successful files move to `Downloads/newegg-imported`,
`Downloads/pcpartpicker-imported` or `Downloads/images-imported`, and
`data/cache_us.json.gz` is refreshed after a price import.
Files modified in the last 10 minutes are picked up at startup. Use
`--process-existing` for older files, `--dry-run` to preview, or `--once` for a
scheduled task. On Windows, `scripts/watch_newegg_downloads.bat` starts it in a
console window; use `pythonw scripts\watch_newegg_downloads.py` for a silent
start. Logs are written to `%LOCALAPPDATA%\pcparts-newegg-watcher\watcher.log`.

### Product images

Product images are not attached automatically just because an image search
returned something. Images are collected as candidates, reviewed side by side,
and only then promoted. There are two collection paths that share the same
verified-image map. A part without a promoted photo can still use the cautious
`/api/image` lookup, which only accepts a search result when its page is on a
trusted retailer/maker domain and the title matches the part exactly; the
category SVG is the error fallback.

#### One-click browser collection

Install `scripts/image_exporter.user.js` in Tampermonkey.

- On a search or category page, click **Collect all pages**. It follows the
  site's pagination automatically, keeps one queue across page loads, stops at
  the last page, and opens the queue. Click **Download all CSV** to get one
  combined file such as `images_newegg_queue_20261130-193246.csv`.
- On a product detail page, click **This page** to collect that product's
  images and download them immediately.
- `Alt+Shift+I` starts or stops a listing run. While running, the button becomes
  **Stop collecting**; collected rows are kept if you stop.
- **Queue** shows everything collected and lets you remove rows before
  downloading.

The batch follows standard `rel="next"` / pagination links, `?page=N` URLs and
path pagination such as Newegg's `/Page-2`, with a 50-page safety limit. It
starts a clean batch (after confirming if the queue already has rows) and
expires after 30 minutes if left running. Newegg search and category pages are
both supported.

Run this from the repository root (the folder containing `app.py`), not from
`Downloads`:

```powershell
cd "D:\deal finder"
py -3.11 scripts\collect_images.py "$HOME\Downloads\images_*.csv"
```

The collector downloads each URL into `data/image_candidates/oneclick/<product>/`,
rejects non-images, tiny images, duplicates and oversized files, strips metadata,
and writes `manifest.csv`, `manifest.json` and a visual `review.html`. Each
product folder also gets a `contact-sheet.jpg` grid so all candidates can be
compared in one image.

For a multi-category drop, put the CSVs in `inbox/` and run:

```powershell
py -3.11 scripts\collect_inbox.py --workers 4
```

It groups files into CPU, memory, motherboard, GPU, case, PSU, storage and
external-storage batches under `data/image_candidates/inbox/`, writes one
review page per category, and creates an index at
`data/image_candidates/inbox/index.html`.

CPU images can be promoted automatically by exact model key:

```powershell
py -3.11 scripts\promote_cpu_images.py --dry-run
py -3.11 scripts\promote_cpu_images.py
```

It skips bundles, laptops and accessories, and refuses images shared by more
than one CPU model. Review the dry-run list before promoting a new batch.

GPU chipset pages use a stricter matcher:

```powershell
py -3.11 scripts\promote_gpu_images.py --dry-run
py -3.11 scripts\promote_gpu_images.py
```

It matches the exact chipset suffix (`Ti`, `Ti Super`, `Super`, `XT`, `XTX`),
requires matching memory when the cache name specifies it, prefers
Founders/Reference photos, and skips water-cooled, refurbished or shared photos.

PSU images use brand, wattage, efficiency, modularity, form factor and model
tokens. Because cache names repeat across wattages, one image is promoted per
part name (the main variant shown on the page):

```powershell
py -3.11 scripts\promote_psu_images.py --dry-run
py -3.11 scripts\promote_psu_images.py
```

Storage uses the two inbox SSD/HDD batches and matches brand, model, capacity,
storage type, interface and form factor. SAS/server and refurbished drives are
skipped:

```powershell
py -3.11 scripts\promote_storage_images.py --dry-run
py -3.11 scripts\promote_storage_images.py
```

Memory requires matching brand, DDR generation, total capacity, speed, module
kit layout and CAS latency:

```powershell
py -3.11 scripts\promote_memory_images.py --dry-run
py -3.11 scripts\promote_memory_images.py
```

Motherboards match brand, socket, form factor and model tokens:

```powershell
py -3.11 scripts\promote_motherboard_images.py --dry-run
py -3.11 scripts\promote_motherboard_images.py
```

Cases match brand, model, form factor and color; fans, panels and other
accessories are skipped:

```powershell
py -3.11 scripts\promote_case_images.py --dry-run
py -3.11 scripts\promote_case_images.py
```

In `review.html`, select one photo per product and
download the selections CSV, then promote them all:

```bash
python scripts/collect_images.py promote-review verified_images.csv
```

For one photo, promote it directly:

```bash
python scripts/collect_images.py promote \
  --name "Intel Arc B580" \
  --file "data/image_candidates/oneclick/intel-arc-b580/01-abcd1234.jpg" \
  --source Newegg \
  --source-page "https://www.newegg.com/p/..."
```

Promotion copies the chosen image into `static/img/parts/` and records it in
`datasets/verified_images.json`, so the part page and social previews use a
guaranteed local image. Use `--refresh` to replace a product's candidates.
`data/image_candidates/` is a local review area and is not committed; promoted
images under `static/img/parts/` are.

#### Batch harvester

The batch harvester collects candidates with the listing title, source page and
a confidence label, then a person or agent compares the actual pictures before
importing one.

```bash
# A first batch from the local price snapshot (6 per category by default)
python scripts/gather_images.py --limit 6

# A specific list with optional specs (category, brand, capacity, wattage, link)
python scripts/gather_images.py --names image_targets.template.csv --per-part 6

# Refresh one category and write contact sheets for quick review
python scripts/gather_images.py --cat gpu --limit 8 --force
```

The command reads exact product pages when a row has a direct retailer link,
then searches Newegg (and optionally Amazon with
`--sources page,newegg,amazon,bing`) for additional angles. It writes:

- `data/image_candidates/<category>/<slug>/c01.jpg` - local review thumbnails.
- `data/image_candidates/<category>/<slug>/meta.json` - title, page, source,
  confidence and original image URL for each candidate.
- `data/image_candidates/review.html` - pick one photo per part and download a
  `verified_images.csv`; selections stay in the browser until exported.
- `data/image_candidates/sheets/*.jpg` - labelled contact sheets for scanning a
  whole batch without opening every folder.

The gallery exports CSV rows with the shared columns:

```csv
name,image_url,source_page,source
```

Save the exported CSV and run:

```bash
python scripts/import_images.py "data/image_candidates/verified_images.csv"
```

The importer re-checks that each URL is still a real image, then writes
`datasets/verified_images.json`. Part pages and Open Graph tags prefer that map;
without a promoted photo the cautious search lookup is used, and the category
placeholder is the final fallback. For a single known remote URL, paste a row
into `modern_images.template.csv` and import it the same way. For images already
downloaded locally, use the one-click promoter above instead; it avoids
depending on the retailer CDN later.

`--force` re-fetches parts that already have a folder, `--dry-run` prints the
target list and queries, `--review-only` rebuilds the gallery and contact sheets
without fetching, and `--no-sheets` skips contact sheets. Amazon is optional
because it rate-limits bulk searches; Newegg plus exact product pages covers most
of the catalog.

## How value is calculated

Higher value means more performance per dollar. Rows are sorted by value
descending by default; rows without a real price are pushed to the bottom.

- **CPU**: CPU Mark / price.
- **GPU**: G3D Mark / price.
- **RAM / storage**: 1 / price per GB.
- **PSU**: watts / price.
- **Motherboard / case / cooler**: 1 / price.

Front-page picks use quality floors:

- Consumer CPUs only: Ryzen 5000/7000/8000/9000, Intel 12th gen or newer.
- Current GPUs only: RTX 40/50, RX 7000/9000, Intel Arc A/B.
- Current/reputable NVMe families only on the front page; the full table still
  includes SATA and older drives.
- Gold-or-better PSUs from current lines only; legacy budget lines such as
  S12III, Essential and Strider are excluded from the top picks.
- Desktop DDR5 only for the front-page RAM picks; ECC/registered, server and
  SO-DIMM kits are excluded. The full table still includes DDR4.
- Prices older than 14 days pause the value rankings instead of showing stale
  numbers as current.
- Price changes over 50% are hidden as likely source changes.

## Features

- Dashboard with current best-value CPU/GPU/NVMe/PSU picks and region-aware
  retailer links.
- Category tables with search, brand, price, category-specific filters, sorting,
  pagination and CSV export. Imported Newegg rows link to the exact product page;
  rows without a stored product URL fall back to retailer search links.
- Server-rendered part detail pages at `/part/<category>/<slug>` with specs,
  benchmark/value data, per-row source timestamps, price history, lowest recorded
  price, variants, alternatives, retailer links, add-to-build, watchlist actions
  and Product/BreadcrumbList/ItemList JSON-LD. Short `/part/<slug>` links redirect
  to the canonical URL and the sitemap includes eligible part pages.
- Part pages include Add to Build, local watchlist and Add to Compare actions.
- Price history charts where at least two snapshots exist, backed by committed
  history snapshots and up to one year of price history retention.
- Best-under-budget landing pages (for example `/best/cpu/under/1000`) with
  canonical URLs and sitemap entries.
- Public `/status` page, per-source freshness, stale-price badges and a Report
  action that feeds a private moderation queue.
- Deal feed (Slickdeals, TechBargains, DealNews, Ben's Bargains,
  r/buildapcsales, Newegg Shell Shocker and Micro Center Top Deals) filtered to
  PC parts, deduplicated, with merchant names, sale/original prices, discount
  percentages, search, minimum-discount and direct-retailer filters, discount
  sorting, relative timestamps, pagination and USD labels. The last good feed is
  saved to `data/deals_us.json.gz` on the running instance, so a restart on the
  same disk serves it immediately; a fresh deploy refetches the feeds. Dead links are hidden after a confirmed 404/410 or
  three connection failures, and alive cards show the last link-check time.
- Per-source deal health on `/sources`, including item counts, last successful
  fetch and the last error, so a blocked or broken source is visible instead of
  silently disappearing.
- Build calculator with auto-suggest, budget auto-build, RAM-generation and PSU
  compatibility checks, and selections persisted in the URL.
- Compare page with an inline search picker, URL-persisted selections, part-page
  links and a mobile card layout for category tables.
- `/health` endpoint plus a scheduled health-check workflow for cache freshness
  and scrape availability.
- Rate limits on `/api/data` and `/api/autobuild`.
- Optional email price alerts with double opt-in, a manage/unsubscribe page, and a weekly digest, backed by Upstash Redis and Resend. Disabled unless `ALERTS_ENABLED=1`, `RESEND_API_KEY`, `ALERT_FROM_EMAIL` and Upstash are configured. The weekly digest workflow is `.github/workflows/alerts-digest.yml`.
- Saved builds, local watchlist, compare selections and theme choice stored in
  browser local storage.
- No account required.
- Cookie consent gate: no advertising script loads unless the visitor accepts.
- Part-page product images through a manually verified image map, with a
  cautious search lookup and category placeholder fallback, one-click browser
  collection, a batch review gallery/contact sheets, locally promoted images,
  and guaranteed 1200x630 PNG Open Graph/Twitter fallback previews.
- Region-path SEO (`/uk`, `/ca`, `/au`, `/de`, etc.) with self-canonicals,
  reciprocal hreflang alternates, `x-default`, and region-aware sitemap URLs.
  Regions without local data are `noindex`.
- Sitemap index with a core sitemap and chunked part sitemaps (40k URLs per file).
- Deals link to matching CPU/GPU/storage/memory/PSU/case part pages only when
  the brand, model and capacity/wattage/generation agree; uncertain matches are
  left unlinked.
- Accessibility/SEO checks: Lighthouse budgets target 80+ desktop performance,
  90+ accessibility/best-practices/SEO and 75+ mobile performance; the scheduled
  workflow enforces those thresholds on the dashboard, category and part pages.

## What is intentionally not promised

- Prices are estimates from public sources, not live retailer inventory.
- Email alerts are optional and off by default. The local watchlist works without accounts, email or configuration.
- Email alerts require Resend, Upstash and the alert cron token; without them the part page shows a clear local-only note.
- Price history keeps up to 365 daily snapshots and depends on
  the scheduled scrape running successfully.
- The simple cookie banner is not a certified CMP for EEA/UK ad traffic.
- Retailer prices are estimates; use the retailer link for the live price.

## License

Original code, documentation, and other original work in this repository are
licensed under the [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE), Copyright (c) 2026 AiGoesBurr.

This is a source-available license with an exclusion for Anthropic, PBC and its
affiliates; it is not OSI-approved open source. Third-party product images,
trademarks, retailer listings, and data sourced from retailers, manufacturers,
or benchmark providers (for example under `static/img/` and `datasets/`) remain
subject to their respective owners' terms and are not licensed under MITNC-1.0.