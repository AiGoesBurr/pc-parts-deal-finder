const { expect } = require("@playwright/test");

async function trackCsp(page) {
  await page.addInitScript(() => {
    window.__cspViolations = [];
    document.addEventListener("securitypolicyviolation", (event) => {
      window.__cspViolations.push(
        `${event.violatedDirective} ${event.blockedURI}`
      );
    });
  });
}

async function expectNoCspViolations(page) {
  const violations = await page.evaluate(() => window.__cspViolations || []);
  expect(violations).toEqual([]);
}

module.exports = { trackCsp, expectNoCspViolations };
