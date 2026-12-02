const { test, expect } = require("@playwright/test");
const { trackCsp, expectNoCspViolations } = require("./helpers");

test("category search, sort and pagination work", async ({ page }) => {
  await trackCsp(page);
  await page.goto("/category/cpu");
  await expect(page.locator("#tbody tr").first()).toBeVisible({ timeout: 30_000 });
  const initialRows = await page.locator("#tbody tr").count();
  expect(initialRows).toBeGreaterThan(0);

  await page.locator("#q").fill("Ryzen");
  await expect(page.locator("#tbody")).toContainText("Ryzen", { timeout: 20_000 });

  await page.locator("#q").fill("");
  await page.locator("#sort").selectOption("price");
  await expect(page.locator("#tbody tr").first()).toBeVisible({ timeout: 20_000 });

  await page.locator("#next").click();
  await expect(page.locator("#pageinfo")).toContainText("Page 2", { timeout: 20_000 });
  await expectNoCspViolations(page);
});
