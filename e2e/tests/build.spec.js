const { test, expect } = require("@playwright/test");
const { trackCsp, expectNoCspViolations } = require("./helpers");

test("build suggestions, export and save work", async ({ page }) => {
  await trackCsp(page);
  await page.goto("/build");
  await expect(page.locator("#sel_cpu")).toBeVisible({ timeout: 30_000 });

  await page.getByRole("button", { name: "Auto-suggest build" }).click();
  await expect(page.locator("#total")).not.toHaveText("0.00", { timeout: 30_000 });
  await expect(page.locator("#buildWhy")).toBeVisible();
  await expect(page.locator("#buildWhy")).toContainText("Estimated load");

  await page.getByRole("button", { name: "Export build" }).click();
  await expect(page.locator("#exportBox")).toBeVisible();
  await expect(page.locator("#exportText")).toHaveValue(/Estimated total:/);

  await page.locator("#buildName").fill("E2E build");
  await page.getByRole("button", { name: "Save build" }).click();
  await expect(page.locator("#buildMsg")).toContainText("Saved");
  await expectNoCspViolations(page);
});

test("a low budget still shows the closest build and marks it over budget", async ({ page }) => {
  await page.goto("/build");
  await expect(page.locator("#sel_cpu")).toBeVisible({ timeout: 30_000 });
  await page.locator("#budget").fill("495");
  await page.getByRole("button", { name: "Auto-build within budget" }).click();
  await expect(page.locator("#buildNotice")).toContainText("over budget by", {
    timeout: 30_000,
  });
  await expect(page.locator("#total")).not.toHaveText("0.00");
});
