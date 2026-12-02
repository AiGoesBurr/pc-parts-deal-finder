const { test, expect } = require("@playwright/test");
const { trackCsp, expectNoCspViolations } = require("./helpers");

test("price history modal opens from the category table", async ({ page }) => {
  await trackCsp(page);
  await page.goto("/category/cpu");
  await expect(page.locator("#tbody tr").first()).toBeVisible({ timeout: 30_000 });
  await page.locator("button[data-history]").first().click();
  await expect(page.locator("#histModal")).toBeVisible();
  await expect(page.locator("#histTitle")).toContainText("Price history");
  await expectNoCspViolations(page);
});
