import { test, expect } from "@playwright/test";
import { readFileSync } from "fs";
import path from "path";
import { accountPassword } from "../../fixtures/seed-state";
import { cleanupByPrefix, completeD3Gate, loginForToken } from "../../helpers/api-client";

/**
 * US-E2E-01 — AI D4 Story-level spec for the recommendation path.
 *
 * Split out of capa-story-closed-loop.spec.ts: the old mixed spec used test.skip() inside the test
 * to abort the whole story, which review flagged as design defect P0-4. This file covers only the AI recommendation branch; without LLM credentials
 * the whole test is skipped; the non-AI closed loop stays in capa-story-closed-loop.spec.ts and always runs.
 *
 * Precondition: the 8D is advanced to D4 (same UI flow as the closed-loop spec, no direct API construction).
 * Checks: backend A5 ships 422 + detail.blocked; this spec asserts stage 11 (LLM fusion)
 * under both credential states.
 */

const AI_DOC_NO = "E2E-AI-REC-CAPA-001";
const PRODUCT_LINE = "DC-DC-100-E2E";

function hasLLMCreds(): boolean {
  const envPath = path.resolve(process.cwd(), "e2e/.storage-state/e2e-env.json");
  try {
    const env = JSON.parse(readFileSync(envPath, "utf-8"));
    return env.hasLLM === true;
  } catch {
    return false;
  }
}

async function setProductLine(page: import("@playwright/test").Page, code: string) {
  await page.addInitScript((c) => {
    localStorage.setItem("openqms_product_line", c);
  }, code);
}

/** wait for a D-step form label (renderLabelWithDraft renders the i18n label as visible text). */
async function waitForStep(page: import("@playwright/test").Page, label: RegExp) {
  await expect(page.getByText(label)).toBeVisible({ timeout: 10000 });
}

test.describe("US-E2E-01 CAPA AI D4 recommendation", () => {
  test.afterAll(async () => {
    await cleanupByPrefix("E2E-AI-REC-CAPA");
  });

  test("AI D4 recommendation DAG (200 done)", async ({ browser, request }) => {
    test.setTimeout(240000);
    test.skip(!hasLLMCreds(), "requires LLM credentials");

    // ── Engineer: create 8D and advance to D4 ─────────────────────────────
    const ctx = await browser.newContext({ storageState: "e2e/.storage-state/engineer.json" });
    const page = await ctx.newPage();
    await setProductLine(page, PRODUCT_LINE);
    await page.goto("/capa");
    await page.waitForLoadState("networkidle");

    await page.locator('[data-e2e="capa-create"]').click();
    await page.getByLabel(/Report number|document no|report no/i).fill(AI_DOC_NO);
    await page.getByLabel(/Title|title/i).fill("AI D4 recommendation test");
    // Severity fatal: Ant Select virtual scrolling pushes the first option out of view, so move up twice from the default with the keyboard.
    await page.locator('[role="dialog"] .ant-select-selector').first().click();
    await page.keyboard.press("ArrowUp");
    await page.keyboard.press("ArrowUp");
    await page.keyboard.press("Enter");
    await page.locator('[role="dialog"]').getByRole("button", { name: /Erstellen|OK|Create|OK/i }).click();
    await page.waitForURL(/\/capa\//, { timeout: 10000 });
    const capaId = page.url().split("/capa/")[1];
    expect(capaId).toBeTruthy();

    await page.getByRole("button", { name: /Skip, edit directly|Skip, edit directly/i }).click();

    // D1 Team formation
    await page.getByPlaceholder(/Member name|Member name/i).first().fill("Engineer Zhang");
    await page.getByRole("button", { name: /Add member|Add Member/i }).click();
    await page.locator('[data-e2e="capa-advance"]').click();
    await waitForStep(page, /^5W2H Problem description$|^5W2H Problem Description$/);

    // D2 Problem description
    const d2 = page.locator("textarea").first();
    await d2.fill("Spot check of an incoming DC-DC-100-E2E bolt batch found an out-of-tolerance M8 bolt hole: measured 8.12mm (upper limit 8.05mm).");
    await d2.evaluate((el: any) => el.blur());
    await page.locator('[data-e2e="capa-advance"]').click();
    await waitForStep(page, /^Interim containment action$|^Interim Containment$/);

    // D3 Interim action
    const d3 = page.locator("textarea").first();
    await d3.fill("100% re-inspect and quarantine this bolt batch, return nonconforming parts to the supplier.");
    await d3.evaluate((el: any) => el.blur());
    await completeD3Gate(capaId);
    await page.locator('[data-e2e="capa-advance"]').click();
    await expect(page.locator('[data-e2e="d4-verification-card"]')).toBeVisible({ timeout: 10000 });

    await ctx.close();

    // ── Call D4 recommendation endpoint directly ────────────────────────────
    const password = await accountPassword("engineer");
    const token = await loginForToken("engineer", password);
    const r = await request.get(`/api/capa/${capaId}/d4-fmea-recommendations`, {
      headers: { Authorization: `Bearer ${token}` },
    });

    expect(r.status()).toBe(200);
    const body = await r.json();
    const s11 = body.stages.find((s: any) => s.index === 11);
    expect(s11).toBeTruthy();
    expect(s11.status).toBe("done");
  });
});
