const { test, expect } = require("@playwright/test");

test.skip(({ isMobile }) => isMobile, "desktop visual baselines");

for (const [path, name] of [
  ["/about", "about"],
  ["/methodology", "methodology"],
  ["/privacy", "privacy"],
]) {
  test(`visual baseline: ${name}`, async ({ page }) => {
    await page.goto(path);
    const decline = page.getByRole("button", { name: "Decline" });
    if (await decline.count()) await decline.click();
    await expect(page.locator("h1").first()).toBeVisible();
    await expect(page).toHaveScreenshot(`${name}.png`, {
      fullPage: true,
      animations: "disabled",
      maxDiffPixelRatio: 0.01,
    });
  });
}
