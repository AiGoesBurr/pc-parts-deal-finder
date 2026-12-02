const { test, expect } = require("@playwright/test");
const { trackCsp, expectNoCspViolations } = require("./helpers");

test("saved build appears on the saved builds page", async ({ page }) => {
  await trackCsp(page);
  await page.goto("/build");
  await expect(page.locator("#sel_cpu")).toBeVisible({ timeout: 30_000 });
  await page.locator("#sel_cpu").selectOption({ index: 1 });
  await page.locator("#buildName").fill("E2E saved build");
  await page.getByRole("button", { name: "Save build" }).click();
  await expect(page.locator("#buildMsg")).toContainText("Saved");
  await page.goto("/savedbuilds");
  await expect(page.locator("#list")).toContainText("E2E saved build");
  await expectNoCspViolations(page);
});
