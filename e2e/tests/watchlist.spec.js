const { test, expect } = require("@playwright/test");
const { trackCsp, expectNoCspViolations } = require("./helpers");

test("watchlist persists a starred part", async ({ page }) => {
  await trackCsp(page);
  await page.goto("/category/cpu");
  const firstPart = page.locator("#tbody tr a").first();
  await expect(firstPart).toBeVisible({ timeout: 30_000 });
  const href = await firstPart.getAttribute("href");
  await page.goto(href);
  await expect(page.locator("#watchBtn")).toBeVisible({ timeout: 30_000 });
  await page.locator("#watchBtn").click();
  await page.goto("/watchlist");
  await expect(page.locator("#wbody tr")).toHaveCount(1, { timeout: 20_000 });
  await expectNoCspViolations(page);
});
