const CACHE = "pcparts-static-v9";
const SHELL_CACHE = "pcparts-shell-v9";
const CACHE_MAX_ENTRIES = 120;
const ASSETS = ["/", "/static/manifest.json", "/static/icons/icon-192.png", "/static/icons/icon-512.png"];
async function cachePut(request, response) {
  const cache = await caches.open(CACHE);
  await cache.put(request, response);
  const keys = await cache.keys();
  if (keys.length > CACHE_MAX_ENTRIES) {
    await Promise.all(keys.slice(0, keys.length - CACHE_MAX_ENTRIES).map((key) => cache.delete(key)));
  }
}
self.addEventListener("install", e => {
  e.waitUntil(caches.open(SHELL_CACHE).then(c => c.addAll(ASSETS)).catch(()=>{}));
  self.skipWaiting();
});
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(keys => Promise.all(
    keys.filter(k => k !== CACHE && k !== SHELL_CACHE).map(k => caches.delete(k))
  )));
  self.clients.claim();
});
self.addEventListener("push", e => {
  let payload = {};
  try { payload = e.data ? e.data.json() : {}; } catch (err) { payload = {}; }
  const title = payload.title || "New PC deals";
  const options = {
    body: payload.body || "Open PC Parts Deal Finder to see today's deals.",
    icon: "/static/icons/icon-192.png",
    badge: "/static/icons/icon-192.png",
    tag: payload.tag || "pcparts-deals",
    data: {url: payload.url || "/deals"},
  };
  e.waitUntil(self.registration.showNotification(title, options));
});
self.addEventListener("notificationclick", e => {
  e.notification.close();
  const target = (e.notification.data && e.notification.data.url) || "/deals";
  e.waitUntil(clients.matchAll({type: "window", includeUncontrolled: true}).then(list => {
    for (const client of list) {
      if (client.url === target && "focus" in client) return client.focus();
    }
    return clients.openWindow(target);
  }));
});
self.addEventListener("fetch", e => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  // Let the browser handle cross-origin requests; caching them in the worker
  // can be blocked by the page CSP connect-src policy.
  if (url.origin !== self.location.origin) return;
  // Let the browser handle API requests directly. Intercepting /api/image in
  // the worker subjects its external image redirect to the worker's connect-src
  // CSP, which browsers report as connect-src violations. API responses are
  // dynamic and must not be served from CacheStorage anyway.
  if (url.pathname.startsWith("/api/")) return;
  // Never serve dynamic pages from cache.
  if (url.pathname === "/deals" || url.pathname === "/search") {
    e.respondWith(fetch(req).catch(() => caches.match(req)));
    return;
  }
  // Account pages (including /account/verify magic-link pages), token-bearing
  // confirmation and unsubscribe pages must never be cached.
  if (
    url.pathname === "/account" ||
    url.pathname.startsWith("/account/") ||
    url.pathname.startsWith("/newsletter/confirm") ||
    url.pathname.startsWith("/newsletter/unsubscribe") ||
    url.pathname.startsWith("/alerts/")
  ) {
    e.respondWith(fetch(req));
    return;
  }
  function cacheable(res) {
    if (!res.ok) return false;
    const cacheControl = (res.headers.get("Cache-Control") || "").toLowerCase();
    return !cacheControl.includes("no-store") && !cacheControl.includes("private");
  }
  // The manifest changes rarely, but an immutable HTTP cache would hide icon
  // or name updates forever. Prefer the network and fall back to cache.
  if (url.pathname === "/static/manifest.json") {
    e.respondWith(fetch(req, {cache: "no-cache"}).then(res => {
      if (res.ok) {
        const copy = res.clone();
        caches.open(SHELL_CACHE).then(c => c.put(req, copy));
      }
      return res;
    }).catch(() => caches.match(req)));
    return;
  }
  // Static assets: cache first, then network.
  if (url.pathname.startsWith("/static/")) {
    e.respondWith(caches.match(req).then(cached => cached || fetch(req).then(res => {
      if (res.ok) {
        const copy = res.clone();
        caches.open(CACHE).then(c => cachePut(req, copy));
      }
      return res;
    })));
    return;
  }
  // Pages: network first, fall back to cache (offline support).
  e.respondWith(fetch(req).then(res => {
    if (cacheable(res)) {
      const copy = res.clone();
      caches.open(CACHE).then(c => cachePut(req, copy));
    }
    return res;
  }).catch(() => caches.match(req)));
});