# Performance checks

These are scheduled checks, not part of every push.

## k6 load test

Start the app with gunicorn, then run:

```bash
gunicorn app:app --workers 1 --threads 4 --bind 127.0.0.1:5000
BASE_URL=http://127.0.0.1:5000 k6 run perf/k6.js
```

The script ramps to 50 virtual users for two minutes. Current thresholds:

- failed requests: under 1%
- home p95: under 500 ms
- deals p95: under 800 ms
- part page p95: under 800 ms
- JSON API p95: under 500 ms

The test sends a unique `CF-Connecting-IP` per VU so API rate limits do not
turn the run into a 429 benchmark.

## Lighthouse CI

`perf/lighthouserc.json` asserts desktop scores of at least:

- Performance: 0.80
- Accessibility: 0.90
- Best Practices: 0.90
- SEO: 0.90

`perf/lighthouserc-mobile.json` runs the same pages with mobile emulation and
uses a 0.75 performance floor. `perf/budgets.json` enforces document, script,
stylesheet, image and total transfer-size budgets plus LCP, CLS and TBT limits.

Run it against a local gunicorn server with:

```bash
npx --yes @lhci/cli autorun --config=./perf/lighthouserc.json
```

The scheduled workflow starts the server automatically.
