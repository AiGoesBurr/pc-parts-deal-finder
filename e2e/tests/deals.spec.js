const { test, expect } = require("@playwright/test");
const { trackCsp, expectNoCspViolations } = require("./helpers");

test("deals category filter and prebuilt cards work", async ({ page }) => {
  await trackCsp(page);
  await page.goto("/deals");
  await expect(page.locator("article.card").first()).toBeVisible({ timeout: 30_000 });

  const image = page.locator("article.card img").first();
  if (await image.count()) {
    await expect(image).toHaveAttribute("src", /\/api\/deal-image/);
  }

  await page.locator("#dealCat").selectOption("prebuilt");
  await expect(page).toHaveURL(/cat=prebuilt/);
  await expect(page.locator("article.card").first()).toBeVisible({ timeout: 30_000 });
  await expect(page.locator("article.card").first()).toContainText("Prebuilts");

  await page.getByRole("button", { name: "Report" }).first().click();
  await expect(page.locator("#dealReportModal")).toBeVisible();
  await page.locator("#dealReportModal").getByRole("button", { name: "Cancel" }).click();
  await expectNoCspViolations(page);
});
