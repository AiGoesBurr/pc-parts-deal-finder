import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

const source = await readFile(
  new URL("./edge-cache-worker.js", import.meta.url),
  "utf8",
);
const { default: worker } = await import(
  "data:text/javascript;base64," + Buffer.from(source).toString("base64")
);

const HTML = (nonce = "abc123") =>
  `<!doctype html><html><head><title>Page</title><script nonce="${nonce}">1</script></head><body>ok</body></html>`;

function setup({ cached = null, origin = null } = {}) {
  const puts = [];
  const pending = [];
  let fetchCalls = 0;
  globalThis.caches = {
    default: {
      match: async () => cached,
      put: async (key, response) => {
        puts.push({ key, response });
      },
    },
  };
  globalThis.fetch = async () => {
    fetchCalls += 1;
    if (!origin) throw new Error("unexpected origin fetch");
    return origin.clone();
  };
  const ctx = {
    waitUntil(promise) {
      pending.push(promise);
    },
  };
  return {
    puts,
    ctx,
    get fetchCalls() {
      return fetchCalls;
    },
    async flush() {
      await Promise.all(pending);
    },
  };
}

function htmlResponse(headers = {}) {
  return new Response(HTML(), {
    status: 200,
    headers: {
      "Content-Type": "text/html; charset=utf-8",
      "Content-Security-Policy": "default-src 'self'; script-src 'nonce-abc123'",
      ...headers,
    },
  });
}

test("origin no-store HTML is passed through uncached with its headers", async () => {
  const origin = htmlResponse({
    "Cache-Control": "no-store, max-age=0",
    "Set-Cookie": "region=uk; Path=/",
  });
  const harness = setup({ origin });
  const request = new Request("https://example.test/newsletter?region=uk");
  const response = await worker.fetch(request, {}, harness.ctx);
  await harness.flush();
  const body = await response.text();

  assert.equal(harness.fetchCalls, 1);
  assert.equal(harness.puts.length, 0);
  assert.equal(response.headers.get("Cache-Control"), "no-store, max-age=0");
  assert.equal(response.headers.get("Set-Cookie"), "region=uk; Path=/");
  assert.ok(body.includes("ok"));
  assert.ok(!body.includes("abc123"));
});

test("private origin HTML is not stored in the shared cache", async () => {
  const origin = htmlResponse({ "Cache-Control": "private, max-age=60" });
  const harness = setup({ origin });
  const request = new Request("https://example.test/leaderboard");
  const response = await worker.fetch(request, {}, harness.ctx);
  await harness.flush();

  assert.equal(harness.puts.length, 0);
  assert.equal(response.headers.get("Cache-Control"), "private, max-age=60");
});

test("live cacheable HTML keeps Set-Cookie but the stored copy drops it", async () => {
  const origin = htmlResponse({
    "Cache-Control": "public, max-age=0",
    "Set-Cookie": "region=uk; Path=/",
  });
  const harness = setup({ origin });
  const request = new Request("https://example.test/leaderboard");
  const response = await worker.fetch(request, {}, harness.ctx);
  await harness.flush();

  assert.equal(harness.puts.length, 1);
  assert.equal(response.headers.get("Set-Cookie"), "region=uk; Path=/");
  assert.equal(
    response.headers.get("Cache-Control"),
    "public, max-age=0",
  );
  const stored = harness.puts[0].response;
  assert.equal(stored.headers.get("Set-Cookie"), null);
  assert.equal(
    stored.headers.get("Cache-Control"),
    "public, max-age=0",
  );
  const storedBody = await stored.text();
  assert.equal(storedBody, HTML());
});

test("cache hit strips any stale Set-Cookie and refreshes the nonce", async () => {
  const cached = new Response(HTML(), {
    status: 200,
    headers: {
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": "public, max-age=0, s-maxage=900",
      "Content-Security-Policy": "script-src 'nonce-abc123'",
      "Set-Cookie": "stale=1; Path=/",
    },
  });
  const harness = setup({ cached });
  const request = new Request("https://example.test/leaderboard");
  const response = await worker.fetch(request, {}, harness.ctx);
  const body = await response.text();

  assert.equal(harness.fetchCalls, 0);
  assert.equal(response.headers.get("Set-Cookie"), null);
  assert.equal(response.headers.get("X-Edge-Cache"), "worker");
  assert.ok(!body.includes("abc123"));
  const csp = response.headers.get("Content-Security-Policy") || "";
  assert.match(csp, /nonce-([A-Za-z0-9_-]+)/);
  assert.ok(!csp.includes("abc123"));
});
