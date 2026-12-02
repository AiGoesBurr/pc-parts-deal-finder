const { test, expect } = require("@playwright/test");
const { trackCsp, expectNoCspViolations } = require("./helpers");

test("service worker serves the shell offline", async ({ page, context }) => {
  await trackCsp(page);
  await page.goto("/");
  await page.evaluate(async () => {
    await navigator.serviceWorker.ready;
    if (!navigator.serviceWorker.controller) {
      await new Promise((resolve) =>
        navigator.serviceWorker.addEventListener("controllerchange", resolve, { once: true })
      );
    }
  });
  await page.reload();
  await context.setOffline(true);
  try {
    await page.reload({ waitUntil: "domcontentloaded" });
    await expect(page.locator("h1").first()).toBeVisible({ timeout: 15_000 });
  } finally {
    await context.setOffline(false);
  }
  await expectNoCspViolations(page);
});
