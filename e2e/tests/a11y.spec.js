const { test, expect } = require("@playwright/test");
const AxeBuilder = require("@axe-core/playwright").default;

// axe injects its own style/script nodes; run accessibility separately from
// the CSP smoke tests so the analyzer is not blocked by the enforced policy.
test.use({ bypassCSP: true });

const pages = [
  ["/", "h1"],
  ["/deals", "article.card"],
  ["/category/cpu", "#tbody tr"],
  ["/build", "#sel_cpu"],
  ["/compare?cat=cpu", "#partSearch"],
  ["/watchlist", "#wtable"],
  ["/part/cpu/amd-ryzen-7-9800x3d", "h1"],
  ["/status", "h1"],
  ["/best/cpu/under/1000", "h1"],
];

for (const [path, selector] of pages) {
  test(`no serious axe violations: ${path}`, async ({ page }) => {
    await page.goto(path);
    await expect(page.locator(selector).first()).toBeVisible({ timeout: 30_000 });
    const results = await new AxeBuilder({ page })
      .withTags(["wcag2a", "wcag2aa"])
      .analyze();
    const serious = results.violations.filter((violation) =>
      ["serious", "critical"].includes(violation.impact)
    );
    expect(
      serious,
      serious.map((v) => `${v.id}: ${v.help} (${v.nodes.length})`).join("\n")
    ).toEqual([]);
  });
}
