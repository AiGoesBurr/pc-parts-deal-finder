# Performance checks

These are scheduled checks, not part of every push.

## k6 load test

Start the app with gunicorn, then run:

```bash
gunicorn app:app --workers 1 --threads 4 --bind 127.0.0.1:5000
BASE_URL=http://127.0.0.1:5000 k6 run perf/k6.js
```

The script ramps to 50 virtual users for two minutes. Thresholds were recorded
from the 2026-12-02 run on the production-shaped server (1 worker, 4 threads):

| Endpoint | Observed p95 | Observed p99 | Threshold p95 | Threshold p99 |
| --- | --- | --- | --- | --- |
| Home | 922 ms | 1.27 s | 1200 ms | 2500 ms |
| Deals | 845 ms | 1.23 s | 1000 ms | 2000 ms |
| Part page | 1.78 s | 2.33 s | 2200 ms | 3500 ms |
| JSON API | 664 ms | 1.17 s | 900 ms | 2000 ms |

Failed requests must stay under 1%. The test sends a unique
`CF-Connecting-IP` per VU so API rate limits do not turn the run into a 429
benchmark. Raise the thresholds only with a new recorded baseline.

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
