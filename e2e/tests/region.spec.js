const { test, expect } = require("@playwright/test");
const { trackCsp, expectNoCspViolations } = require("./helpers");

test("region switcher preserves the selected market", async ({ page }) => {
  await trackCsp(page);
  await page.goto("/");
  const region = page.locator('select[aria-label="Retail region"]');
  if (!(await region.isVisible())) {
    await page.locator(".navbar-toggler").click();
  }
  await region.selectOption("uk");
  await page.waitForURL(/\/uk\/?$/, { timeout: 20_000 });
  await expect(region).toHaveValue("uk");
  await expect(page.locator('link[rel="canonical"]')).toHaveAttribute(
    "href",
    /\/uk\/?$/
  );
  await expectNoCspViolations(page);
});

test("generated part links keep the regional path", async ({ page }) => {
  await page.goto("/uk/category/cpu");
  const link = page.locator('#tbody a[href*="/part/"]').first();
  await expect(link).toHaveAttribute("href", /^\/uk\/part\//);
});
