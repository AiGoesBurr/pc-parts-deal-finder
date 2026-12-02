const { test, expect } = require("@playwright/test");
const { trackCsp, expectNoCspViolations } = require("./helpers");

test("compare adds two parts and renders a table", async ({ page }) => {
  await trackCsp(page);
  await page.goto("/compare?cat=cpu");
  const search = page.locator("#partSearch");
  await expect(search).toBeVisible();

  await search.fill("Ryzen");
  const ryzen = page.locator("#searchResults button").filter({ hasText: "Ryzen" }).first();
  await expect(ryzen).toBeVisible({ timeout: 20_000 });
  await ryzen.click();
  await expect(page.locator("#selectedChips")).toContainText("Ryzen");

  await search.fill("Intel");
  const intel = page.locator("#searchResults button").filter({ hasText: "Intel" }).first();
  await expect(intel).toBeVisible({ timeout: 20_000 });
  await intel.click();
  await expect(page.locator("#selectedChips")).toContainText("Intel");

  await expect(page.locator("#chead th")).toHaveCount(3, { timeout: 20_000 });
  await expect(page.locator("#cbody tr").first()).toBeVisible();
  await expectNoCspViolations(page);
});
