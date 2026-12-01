import { test, expect } from "@playwright/test";

test.describe("i18n language switcher", () => {
  test.beforeEach(async ({ page }) => {
    await page.goto("/login");
    await page.waitForLoadState("networkidle");
  });

  test("login page can switch between German and English", async ({ page }) => {
    // Switch to German first (browser default might be English)
    await page.click('.ant-segmented-item:has-text("Deutsch")');
    await page.waitForTimeout(500);

    // German labels (Ant Design button text may contain extra spaces)
    await expect(page.locator('button[type="submit"]')).toContainText(/Anmelden/);
    await expect(page.locator('input[placeholder="Benutzername"]')).toBeVisible();
    await expect(page.locator('input[placeholder="Passwort"]')).toBeVisible();
    await expect(page.locator('text=Intelligente Qualitätsmanagement-Plattform')).toBeVisible();

    // Switch to English
    await page.click('.ant-segmented-item:has-text("English")');
    await page.waitForTimeout(500);

    await expect(page.locator('button[type="submit"]')).toContainText("Login");
    await expect(page.locator('input[placeholder="Username"]')).toBeVisible();
    await expect(page.locator('input[placeholder="Password"]')).toBeVisible();
    await expect(page.locator('text=Intelligent Quality Management Platform')).toBeVisible();

    // Language preference persisted in localStorage
    const locale = await page.evaluate(() => localStorage.getItem("openqms_locale"));
    expect(locale).toBe("en-US");

    // Switch back to German
    await page.click('.ant-segmented-item:has-text("Deutsch")');
    await page.waitForTimeout(500);
    await expect(page.locator('button[type="submit"]')).toContainText(/Anmelden/);
  });

  test("login page loads English when localStorage already en-US", async ({ page }) => {
    await page.evaluate(() => {
      localStorage.setItem("openqms_locale", "en-US");
    });
    await page.reload();
    await page.waitForLoadState("networkidle");
    await expect(page.locator('button[type="submit"]')).toContainText("Login");
  });
});
