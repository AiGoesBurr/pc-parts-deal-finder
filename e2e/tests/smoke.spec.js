const { test, expect } = require("@playwright/test");
const { trackCsp, expectNoCspViolations } = require("./helpers");

for (const [path, selector] of [
  ["/", "h1"],
  ["/deals", "article.card"],
  ["/category/cpu", "#tbody tr"],
  ["/part/cpu/amd-ryzen-7-9800x3d", "h1"],
  ["/build", "#sel_cpu"],
  ["/compare?cat=cpu", "#partSearch"],
  ["/watchlist", "#wtable"],
]) {
  test(`page loads without CSP violations: ${path}`, async ({ page }) => {
    await trackCsp(page);
    await page.goto(path);
    await expect(page.locator(selector).first()).toBeVisible({ timeout: 30_000 });
    await expectNoCspViolations(page);
  });
}
