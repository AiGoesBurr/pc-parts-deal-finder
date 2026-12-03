const { test, expect } = require("@playwright/test");
const { trackCsp, expectNoCspViolations } = require("./helpers");

test("compare adds two parts and renders a table", async ({ page }) => {
  await trackCsp(page);
  await page.goto("/compare?cat=cpu");
  const search = page.locator("#partSearch");
  await expect(search).toBeVisible();

  const ryzenResponse = page.waitForResponse((response) => {
    const url = new URL(response.url());
    return url.pathname === "/api/data/cpu" && url.searchParams.get("q") === "Ryzen";
  });
  await search.fill("Ryzen");
  await ryzenResponse;
  const ryzen = page.locator("#searchResults button").filter({ hasText: "Ryzen" }).first();
  await expect(ryzen).toBeVisible({ timeout: 20_000 });
  await ryzen.click();
  await expect(page.locator("#selectedChips")).toContainText("Ryzen");

  const intelResponse = page.waitForResponse((response) => {
    const url = new URL(response.url());
    return url.pathname === "/api/data/cpu" && url.searchParams.get("q") === "Intel";
  });
  await search.fill("Intel");
  await intelResponse;
  const intel = page.locator("#searchResults button").filter({ hasText: "Intel" }).first();
  await expect(intel).toBeVisible({ timeout: 20_000 });
  await intel.click();
  await expect(page.locator("#selectedChips")).toContainText("Intel");

  await expect(page.locator("#chead th")).toHaveCount(3, { timeout: 20_000 });
  await expect(page.locator("#cbody tr").first()).toBeVisible();
  await expectNoCspViolations(page);
});
