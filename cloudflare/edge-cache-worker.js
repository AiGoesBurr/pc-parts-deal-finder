/**
 * Cloudflare edge cache for anonymous HTML pages.
 *
 * HTML responses carry a per-request CSP nonce. Caching the page as-is would
 * break inline scripts on the next request, so this worker caches the rendered
 * page and replaces the nonce (in both the HTML and the CSP header) on every
 * response. Account pages bypass the cache entirely.
 *
 * Deploy with scripts/deploy_edge_cache_worker.py. This file is plain
 * JavaScript for the Workers module format.
 */

const CACHEABLE = /^\/(?:(?:uk|ca|au|de|fr|es|it|in|nz|ie|be|se)\/)?(?:$|deals|category\/[a-z_]+|part\/[a-z_]+\/[^/]+|best\/[a-z_]+\/under\/\d+|cheapest\/[a-z_]+|price-history\/[a-z_]+\/[^/]+|compare\/[a-z_]+\/[^/]+\/vs\/[^/]+|build|compat|leaderboard|methodology|sources|status|about|contact|privacy|buildtemplates|guide\/[^/]+|install|newsletter)\/?$/;
const TEST_PREFIX = "/edge-worker-test";
const HTML_CACHE_CONTROL = "public, max-age=0, s-maxage=300, stale-while-revalidate=1800";
const DEAL_HTML_CACHE_CONTROL = "public, max-age=0, s-maxage=900, stale-while-revalidate=1800";
const STATIC_HTML_CACHE_CONTROL = "public, max-age=0, s-maxage=3600, stale-while-revalidate=7200";
// Deal and part data can tolerate 15 minutes; static pages can stay warm longer.
const DEAL_HTML = /^\/(?:(?:uk|ca|au|de|fr|es|it|in|nz|ie|be|se)\/)?(?:$|deals|category\/[a-z_]+|part\/[a-z_]+\/[^/]+|best\/[a-z_]+\/under\/\d+|cheapest\/[a-z_]+|price-history\/[a-z_]+\/[^/]+|compare\/[a-z_]+\/[^/]+\/vs\/[^/]+|leaderboard)\/?$/;
// Pages that do not change with the deal/price data can stay warm longer.
const STATIC_HTML = /^\/(?:(?:uk|ca|au|de|fr|es|it|in|nz|ie|be|se)\/)?(?:build|compat|buildtemplates|guide\/[^/]+|install|methodology|about|contact|privacy)\/?$/;

function htmlCacheControl(path) {
  if (STATIC_HTML.test(path)) return STATIC_HTML_CACHE_CONTROL;
  if (DEAL_HTML.test(path)) return DEAL_HTML_CACHE_CONTROL;
  return HTML_CACHE_CONTROL;
}

function cacheKey(request, region) {
  const url = new URL(request.url);
  url.searchParams.set("__edge_region", region);
  return new Request(url.toString(), { method: "GET" });
}

function regionFrom(request) {
  const cookie = request.headers.get("Cookie") || "";
  const match = cookie.match(/(?:^|;\s*)region=([a-z]{2})(?:;|$)/);
  return match ? match[1] : "us";
}

function replaceNonce(response, html) {
  const csp = response.headers.get("Content-Security-Policy") || "";
  const match = csp.match(/nonce-([A-Za-z0-9_-]+)/);
  if (!match) return { html, csp };
  const nonce = crypto.randomUUID().replace(/-/g, "");
  return {
    html: html.split(match[1]).join(nonce),
    csp: csp.split(`nonce-${match[1]}`).join(`nonce-${nonce}`),
  };
}

function isCacheableResponse(response) {
  const cacheControl = (response.headers.get("Cache-Control") || "").toLowerCase();
  return !cacheControl.includes("no-store") && !cacheControl.includes("private");
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const isTest = url.pathname === TEST_PREFIX || url.pathname.startsWith(TEST_PREFIX + "/");
    const path = isTest ? url.pathname.slice(TEST_PREFIX.length) || "/" : url.pathname;
    const cacheControl = htmlCacheControl(path);

    if (request.method !== "GET" || !CACHEABLE.test(path)) {
      return fetch(request);
    }
    // Avoid unbounded cache entries from arbitrary search/filter parameters.
    const allowedParams = new Set(["page", "sort", "order", "region"]);
    for (const key of url.searchParams.keys()) {
      if (!allowedParams.has(key)) return fetch(request);
    }
    const cookies = request.headers.get("Cookie") || "";
    if (cookies.includes("pcparts_session=")) {
      return fetch(request);
    }

    // Test-mode requests are rewritten to the real path and always bypass the
    // shared cache so a deployment can be checked without polluting it.
    const region = regionFrom(request);
    const key = cacheKey(request, region);
    const cache = caches.default;

    let response = isTest ? null : await cache.match(key);
    const fromCache = Boolean(response);
    if (!response) {
      // Ask the origin for gzip so large HTML pages use less origin egress.
      // fetch() hands us a decoded body, so the cached copy stays plain text.
      const headers = new Headers(request.headers);
      headers.set("Accept-Encoding", "gzip");
      const originRequest = new Request(request, { headers });
      if (isTest) {
        const originUrl = new URL(request.url);
        originUrl.pathname = path;
        response = await fetch(new Request(originUrl.toString(), {
          method: "GET",
          headers,
        }));
      } else {
        response = await fetch(originRequest);
      }
      const type = response.headers.get("Content-Type") || "";
      const originCacheControl = response.headers.get("Cache-Control") || "";
      const effectiveCacheControl = originCacheControl || cacheControl;
      if (response.ok && type.includes("text/html") && !isTest && isCacheableResponse(response)) {
        const body = await response.clone().text();
        const cachedHeaders = new Headers(response.headers);
        cachedHeaders.delete("Set-Cookie");
        cachedHeaders.delete("Content-Length");
        // The body was decoded above; never attach a stale gzip header to it.
        cachedHeaders.delete("Content-Encoding");
        cachedHeaders.set("Cache-Control", effectiveCacheControl);
        ctx.waitUntil(cache.put(
          key,
          new Response(body, { status: response.status, headers: cachedHeaders }),
        ));
      }
    }

    const type = response.headers.get("Content-Type") || "";
    if (!type.includes("text/html")) return response;

    const originCacheControl = response.headers.get("Cache-Control") || "";
    const html = await response.text();
    const replaced = replaceNonce(response, html);
    const headers = new Headers(response.headers);
    headers.delete("Content-Length");
    if (fromCache) headers.delete("Set-Cookie");
    headers.delete("Content-Encoding");
    headers.set("X-Edge-Cache", isTest ? "test" : "worker");
    headers.set("Content-Security-Policy", replaced.csp);
    headers.set("Cache-Control", isTest
      ? "no-store"
      : (originCacheControl || cacheControl));
    return new Response(replaced.html, { status: response.status, headers });
  },
};
