const { test, expect } = require("@playwright/test");
const { trackCsp, expectNoCspViolations } = require("./helpers");

test("category page reports an API failure instead of staying blank", async ({ page }) => {
  await trackCsp(page);
  await page.route("**/api/data/cpu*", (route) =>
    route.fulfill({ status: 500, contentType: "application/json", body: '{"error":"test"}' })
  );
  await page.goto("/category/cpu");
  await expect(page.locator("#count")).toContainText("Could not load parts", {
    timeout: 20_000,
  });
  await expectNoCspViolations(page);
});
