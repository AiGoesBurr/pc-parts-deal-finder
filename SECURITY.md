# Security

## Reporting

Do not open a public issue for a suspected vulnerability. Contact the site owner
through the contact page and include the affected URL, a short reproduction, and
the impact you believe it has.

## Automated checks

The `Security` GitHub Actions workflow runs on pushes, pull requests and weekly:

- **SAST:** Bandit with high-severity findings failing the build.
- **SCA:** `pip-audit` for the locked Python runtime and Web Push dependencies,
  plus `npm audit` for the Playwright toolchain.
- **Secret scanning:** `detect-secrets` over tracked source and configuration
  files. `.env` files, generated data, vendor bundles and static hashes are
  excluded.
- **DAST and API/auth smoke checks:** `scripts/dast_smoke.py`, scheduled weekly
  and runnable manually against a deployed site. Set the `DAST_URL` repository
  variable to choose the target; it defaults to the public site.

Run the same checks locally:

```bash
pip install --require-hashes -r requirements.txt
pip install --require-hashes -r requirements-push.txt
pip install -r requirements-dev.txt
bandit app.py accounts.py alerts.py analytics.py autobuild.py cache.py \
  deal_health.py deal_images.py deal_reports.py deal_store.py deal_verify.py \
  images.py mailer.py monetization.py newsletter.py og_image.py push.py \
  ranking.py retailer_api.py url_guard.py lib/redis.py -lll
pip-audit -r requirements.txt -r requirements-push.txt
detect-secrets scan --all-files \
  --exclude-files '(^|/)(data|datasets|dist|e2e|static|templates|__pycache__|\.git|\.pytest_cache)(/|$)|(^|/)\.env$'
python scripts/dast_smoke.py
```

The DAST script only reads pages and sends empty requests to protected
endpoints. It is not an intrusive scanner and does not modify data.

## Current controls

- Nonce-based CSP, HSTS, frame denial, MIME sniffing protection and restrictive
  Permissions Policy.
- Token-protected operational APIs and HTTP Basic moderation with rate limits.
- Hashed, HttpOnly, Secure, SameSite session cookies for magic-link accounts.
- Signed first-party outbound redirects and URL validation before server-side
  fetches.
- `defusedxml` for untrusted RSS/XML input.
- Hash-pinned Python installs, SHA-pinned GitHub Actions, and Dependabot updates.
- The legacy PCPartPicker mirror client is installed with `--no-deps` from
  `pcpartpicker-no-deps.txt`; the runtime uses the hash-pinned secure `aiohttp`
  version, so upstream's stale `aiohttp==3.7.3` metadata is not installed and is
  kept out of the scanned runtime dependency graph.
- PyYAML is pinned to the latest release for the development-only Bandit and
  detect-secrets tools. CVE-2026-142207 has no fixed PyYAML release yet; it is
  documented as a time-limited Snyk risk acceptance in `.snyk`. The runtime
  application does not parse YAML.
- Upstash-backed storage for alerts, accounts, moderation, analytics and push
  subscriptions.
- The optional live Newegg quote is server-side and feature-flagged. It calls
  only fixed Newegg endpoints, validates every part name against the local
  catalog before searching, rate-limits the public API, caches results for 30
  minutes and never accepts a user-supplied URL.
- Google Tag Manager and AdSense are consent-gated behind the cookie banner;
  declining keeps analytics and advertising scripts off.
- Newsletter sends fail closed without `NEWSLETTER_POSTAL_ADDRESS`, include a
  visible unsubscribe link and postal address, and link to this site rather
  than directly to tracked retailer links.
- The affiliate deep-link adapter is disabled unless both
  `RAKUTEN_AFFILIATE_ENABLED=1` and `RAKUTEN_SITE_ID` are configured; it only
  wraps Newegg URLs in the network's `click.linksynergy` link format.

## Residual risks

- Newegg's public AI-skill MCP endpoints are undocumented. They may change,
  rate-limit or be unavailable, and server-side commercial use should be
  confirmed with Newegg. `NEWEGG_LIVE_QUOTE=0` disables the feature; failures
  fall back to the catalog estimate without exposing upstream errors.
- An exact model match is not guaranteed. The Build page labels a quote as
  partial when a selected part has no matching Newegg listing and keeps the
  catalog estimate for that part.
