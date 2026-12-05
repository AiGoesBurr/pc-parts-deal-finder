const { test, expect } = require("@playwright/test");

test("analytics and ads wait for explicit consent", async ({ page }) => {
  await page.goto("/");
  await expect(page.locator("#cookieBanner")).toBeVisible();
  expect(await page.evaluate(() => Boolean(window.__gtmLoaded))).toBeFalsy();
  expect(
    await page.evaluate(() =>
      Boolean(document.querySelector('script[src*="googletagmanager"]'))
    )
  ).toBeFalsy();

  await page.getByRole("button", { name: "Accept analytics & ads" }).click();

  await expect
    .poll(() => page.evaluate(() => Boolean(window.__gtmLoaded)))
    .toBeTruthy();
  expect(
    await page.evaluate(() =>
      Boolean(document.querySelector('script[src*="googletagmanager"]'))
    )
  ).toBeTruthy();
});

test("declining keeps analytics off", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("button", { name: "Decline" }).click();
  expect(await page.evaluate(() => localStorage.getItem("cookieConsent"))).toBe(
    "declined"
  );
  expect(await page.evaluate(() => Boolean(window.__gtmLoaded))).toBeFalsy();
  expect(
    await page.evaluate(() =>
      Boolean(document.querySelector('script[src*="googletagmanager"]'))
    )
  ).toBeFalsy();
});
