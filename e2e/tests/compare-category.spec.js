const { test, expect } = require("@playwright/test");
const { trackCsp, expectNoCspViolations } = require("./helpers");

test("compare selected rows from the category table", async ({ page }) => {
  await trackCsp(page);
  await page.goto("/category/cpu");
  const rows = page.locator("#tbody tr");
  await expect(rows.first()).toBeVisible({ timeout: 30_000 });
  const boxes = page.locator(".rowSel");
  await boxes.nth(0).check();
  await boxes.nth(1).check();
  await page.locator("#compareBtn").click();
  await page.waitForURL(/\/compare\?cat=cpu&parts=/, { timeout: 20_000 });
  await expect(page.locator("#chead th")).toHaveCount(3, { timeout: 20_000 });
  await expectNoCspViolations(page);
});
