import { test, expect } from "@playwright/test";
import { readFileSync } from "fs";
import path from "path";
import { accountPassword } from "../../fixtures/seed-state";
import { cleanupByPrefix, completeD3Gate, loginForToken, authedApi } from "../../helpers/api-client";

/**
 * US-E2E-01 — 8D credentialed closed-loop story spec（Spec C / P2-11）。
 *
 * Covers the core story chain up to the D8 document gate hand-over, 8 TRANSITION audit assertions and viewer read-only.D3 gate
 * An AI report must be generated and the manual execution recorded before D4; D4 AI recommendation assertions are split into
 * capa-story-ai-recommend.spec.ts。
 *
 * Runs in parallel with m1-core/capa.spec.ts (D1->D2 smoke), capa-ai-draft.spec.ts (button visibility),
 * capa-story-ai-recommend.spec.ts(AI D4 recommendation); uses its own number prefix
 * E2E-STORY-CAPA-, so afterAll cleanup does not conflict.
 *
 * Design trade-offs:
 * - Audit assertions use GET /api/admin/logs/audit?table_name=capa_eightd (admin token), filtered by record_id on the client.
 *   The story 1 CREATE + 8 TRANSITION (D1->D2...D6->D7_PREVENTION, D7_PREVENTION->D7_COMPLETED by engineer,
 *   D7_COMPLETED→D8_GATE_PENDING by manager) are read back here.
 *   (The PROGRESS draft said /api/audit-logs?target_id, but that endpoint does not exist; admin/logs/audit has no record_id filter,
 *   client-side filtering is equivalent and needs no new backend endpoint - Surgical Changes.)
 * - D4 Verification sub-flow assertions (method / conclusion / retry_count) are covered in a separate test using the same
 *   create→D4 setup helper as the main story, avoiding duplicate login/seed code.
 */

const STORY_DOC_NO = "E2E-STORY-CAPA-001";
const D4_SUBFLOW_DOC_NO = "E2E-STORY-CAPA-D4-001";
const D4_BASE_DOC_NO = "E2E-STORY-CAPA-D4-BASE-001";
const PRODUCT_LINE = "DC-DC-100-E2E";

function noLlmCreds(): boolean {
  const envPath = path.resolve(process.cwd(), "e2e/.storage-state/e2e-env.json");
  try {
    return JSON.parse(readFileSync(envPath, "utf-8")).hasLLM !== true;
  } catch {
    return true;
  }
}

async function setProductLine(page: import("@playwright/test").Page, code: string) {
  await page.addInitScript((c) => {
    localStorage.setItem("openqms_product_line", c);
  }, code);
}

/** Read back the audit log of a CAPA (admin token), filtered by record_id on the client.
 *  Pass start (ISO) to limit the window so CAPA audit logs accumulated across runs do not overflow the 200-row page limit. */
async function fetchCapaAuditLogs(capaId: string, start?: string) {
  const adminPw = await accountPassword("admin");
  const token = await loginForToken("admin", adminPw);
  const ac = await authedApi(token);
  const r = await ac.get("/admin/logs/audit", {
    params: { table_name: "capa_eightd", page: 1, page_size: 200, ...(start ? { start } : {}) },
  });
  return (r.data.items as any[]).filter((l) => l.record_id === capaId);
}

/** wait for a D-step form label (renderLabelWithDraft renders the i18n label as visible text). */
async function waitForStep(page: import("@playwright/test").Page, label: RegExp) {
  await expect(page.getByText(label)).toBeVisible({ timeout: 10000 });
}

/** Create an 8D and advance it to D4 (engineer). Returns page/context/capId; the caller closes the context. */
async function createCapaAndAdvanceToD4(
  browser: import("@playwright/test").Browser,
  docNo: string,
) {
  const ctx = await browser.newContext({ storageState: "e2e/.storage-state/engineer.json" });
  const page = await ctx.newPage();
  await setProductLine(page, PRODUCT_LINE);
  await page.goto("/capa");
  await page.waitForLoadState("networkidle");

  // Step 1: create 8D
  await page.locator('[data-e2e="capa-create"]').click();
  await page.getByLabel(/Report number|document no|report no/i).fill(docNo);
  await page.getByLabel(/Title|title/i).fill("Incoming bolt dimension out of tolerance");
  // Severity fatal. Ant Select virtual scrolling scrolls to the selected option (default general); the first option fatal is out of view and not in the DOM,
  // so move up twice from general to fatal with the keyboard and press Enter (the virtual list renders around the active option).
  await page.locator('[role="dialog"] .ant-select-selector').first().click();
  await page.keyboard.press("ArrowUp");
  await page.keyboard.press("ArrowUp");
  await page.keyboard.press("Enter");
  await page.locator('[role="dialog"]').getByRole("button", { name: /Erstellen|OK|Create|OK/i }).click();
  await page.waitForURL(/\/capa\//, { timeout: 10000 });
  const capId = page.url().split("/capa/")[1];
  expect(capId).toBeTruthy();

  // After creation the lessons-learned dialog opens; skip it and go to editing.
  await expect(page.getByRole("button", { name: /Skip, edit directly|Skip, edit directly/i })).toBeVisible({ timeout: 8000 });
  await page.getByRole("button", { name: /Skip, edit directly|Skip, edit directly/i }).click();

  // Step 2: D1 Team formation
  await page.getByPlaceholder(/Member name|Member name/i).first().fill("Engineer Zhang");
  await page.getByRole("button", { name: /Add member|Add Member/i }).click();
  await page.locator('[data-e2e="capa-advance"]').click();
  await waitForStep(page, /^5W2H Problem description$|^5W2H Problem Description$/);

  // Step 3: D2 Problem description
  const d2 = page.locator("textarea").first();
  await d2.fill("Spot check of an incoming DC-DC-100-E2E bolt batch found an out-of-tolerance M8 bolt hole: measured 8.12mm (upper limit 8.05mm).");
  await d2.evaluate((el: any) => el.blur());
  await page.locator('[data-e2e="capa-advance"]').click();
  await waitForStep(page, /^Interim containment action$|^Interim Containment$/);

  // Step 4: D3 Interim action
  const d3 = page.locator("textarea").first();
  await d3.fill("100% re-inspect and quarantine this bolt batch, return nonconforming parts to the supplier.");
  await d3.evaluate((el: any) => el.blur());
  await completeD3Gate(capId);
  await page.locator('[data-e2e="capa-advance"]').click();
  // Step 5: D4 — Use the verification card testid as sentinel.
  await expect(page.locator('[data-e2e="d4-verification-card"]')).toBeVisible({ timeout: 10000 });

  return { page, context: ctx, capId };
}

test.describe("US-E2E-01 CAPA 8D closed-loop story", () => {
  test.afterAll(async () => {
    await cleanupByPrefix("E2E-STORY-CAPA");
  });

  test("core chain: create → D1..D7 → D8 gate handoff + viewer read-only + audit trail", async ({ browser }) => {
    test.setTimeout(240000); // The full story drives 8 advances + D7 disposition + three roles, far beyond the default 30s.
    test.skip(noLlmCreds(), "requires LLM credentials");
    // Audit window start (5s margin for clock drift).
    const auditStart = new Date(Date.now() - 5000).toISOString();

    // ── Engineer: create + D1..D7 ──────────────────────────────────────────
    const { page, context: engCtx, capId } = await createCapaAndAdvanceToD4(browser, STORY_DOC_NO);

    // D4 Root cause is entered manually by the engineer (AI recommendation assertions moved to capa-story-ai-recommend.spec.ts).
    const aggregateRootCause = "On-site root cause: worn locating pin of the bolt hole leads to oversized hole";
    const d4Textarea = page.locator("textarea").first();
    await d4Textarea.fill(aggregateRootCause);
    await d4Textarea.evaluate((el: any) => el.blur());

    // D4 On-site verification: method measurement, fill in result, submit passed, satisfies the D4->D5 gate.
    await page.locator('[data-e2e="d4-verification-new"]').click();
    await page.locator('[data-e2e="verification-method"] .ant-select-selector').click();
    await page.locator('.ant-select-dropdown:visible .ant-select-item-option-content')
      .filter({ hasText: /Measurement|Measurement/i }).first().click();
    await page.locator('[data-e2e="verification-result"] textarea')
      .fill("Measured hole 8.12mm out of tolerance, locating pin worn 0.07mm, root cause verified");
    await page.locator('[data-e2e="verify-pass"]').click();
    const aggregateVerification = page
      .locator('[data-e2e^="verification-item-"]')
      .filter({ hasText: aggregateRootCause });
    await expect(aggregateVerification.locator('[data-e2e^="verification-conclusion-"]'))
      .toContainText(/Passed|Passed/i, { timeout: 10000 });

    // D4→D5 Gate requires the current root cause to be verified; advance.
    await page.locator('[data-e2e="capa-advance"]').click();
    await waitForStep(page, /^Permanent corrective action$|^Permanent Corrective Action$/);

    // Step 6: D5 Permanent action
    const d5 = page.locator("textarea").first();
    await d5.fill("Replace the locating pin, establish a periodic wear check and calibrate the hole machining fixture.");
    await d5.evaluate((el: any) => el.blur());
    await page.locator('[data-e2e="capa-advance"]').click();
    await waitForStep(page, /^Effectiveness verification$|^Effect Verification$/);

    // Step 7: D6 Implementation verification
    const d6 = page.locator("textarea").first();
    await d6.fill("After replacement 3 consecutive sampled batches had conforming holes, CPK 1.67.");
    await d6.evaluate((el: any) => el.blur());
    const d7RecommendationsResponsePromise = page.waitForResponse(
      (res) => res.url().includes(`/api/capa/${capId}/d7-fmea-recommendations`) && res.request().method() === "GET"
    );
    await page.locator('[data-e2e="capa-advance"]').click();
    await waitForStep(page, /^Recurrence prevention$|^Prevent Recurrence$/);
    const d7RecommendationsResponse = await d7RecommendationsResponsePromise;
    expect(d7RecommendationsResponse.ok()).toBeTruthy();

    // Step 8: D7 Recurrence prevention - engineer completes D7 and enters the manager approval edge.
    const d7 = page.locator("textarea").first();
    await d7.fill("Add the locating pin wear check to first article inspection + weekly maintenance checklist.");
    await d7.evaluate((el: any) => el.blur());
    // D7 Recommendations (FMEA nodes) must each be dispositioned by the engineer in D7_PREVENTION before D7 can be completed. Mark all as no update needed (skip).
    const d7Items = page.locator('[data-e2e^="d7-node-action-"]');
    await expect(d7Items.first()).toBeVisible({ timeout: 10000 });
    const d7Count = await d7Items.count();
    expect(d7Count).toBeGreaterThan(0);
    for (let i = 0; i < d7Count; i++) {
      await d7Items.nth(i).locator('[data-e2e="d7-skip"]').click();
      await expect(d7Items.nth(i).locator('[data-e2e="d7-action-status"]')).toBeVisible({ timeout: 10000 });
    }
    await expect(page.locator('[data-e2e="capa-advance"]')).toBeVisible();
    await page.locator('[data-e2e="capa-advance"]').click();
    await expect(page.locator('[data-e2e="capa-status"]')).toHaveText("D7_COMPLETED");
    await engCtx.close();

    // ── Manager: D7_COMPLETED→D8_GATE_PENDING Document gate hand-over ───────────────
    const mgrCtx = await browser.newContext({ storageState: "e2e/.storage-state/manager.json" });
    const mPage = await mgrCtx.newPage();
    await setProductLine(mPage, PRODUCT_LINE);
    await mPage.goto(`/capa/${capId}`);
    await mPage.waitForLoadState("networkidle");
    await expect(mPage.locator('[data-e2e="capa-status"]')).toHaveText("D7_COMPLETED");

    // Manager Only perform the D7_COMPLETED->D8_GATE_PENDING approval edge.
    await expect(mPage.locator('[data-e2e="capa-advance"]')).toBeVisible();
    await mPage.locator('[data-e2e="capa-advance"]').click();
    await mPage.waitForLoadState("networkidle");
    await expect(mPage.locator('[data-e2e="capa-status"]')).toHaveText("D8_GATE_PENDING");
    await expect(mPage.locator('[data-e2e="doc-gate-panel"]')).toBeVisible({ timeout: 10000 });
    await expect(mPage.locator('[data-e2e="capa-advance"]')).toBeHidden();
    await mgrCtx.close();

    // ── Viewer: Read-only assertions ─────────────────────────────────────────────────
    const viewCtx = await browser.newContext({ storageState: "e2e/.storage-state/viewer.json" });
    const vPage = await viewCtx.newPage();
    await setProductLine(vPage, PRODUCT_LINE);
    await vPage.goto("/capa");
    await vPage.waitForLoadState("networkidle");
    // The list shows the story 8D in the document gate.
    await expect(vPage.locator(`[data-e2e="row-${STORY_DOC_NO}"]`)).toBeVisible({ timeout: 10000 });
    // Read-only users have no create entry.
    await expect(vPage.locator('[data-e2e="capa-create"]')).toBeHidden();
    // Open the detail page; document gate and global advance button are read-only for viewer.
    await vPage.locator(`[data-e2e="row-${STORY_DOC_NO}"]`).getByRole("button", { name: /Process|Process/i }).click();
    await vPage.waitForURL(/\/capa\//);
    await expect(vPage.locator('[data-e2e="capa-status"]')).toHaveText("D8_GATE_PENDING");
    await expect(vPage.locator('[data-e2e="doc-gate-panel"]')).toBeVisible({ timeout: 10000 });
    await expect(vPage.locator('[data-e2e="capa-advance"]')).toBeHidden();
    await viewCtx.close();

    // ── Audit trail assertion: 1 CREATE + 8 TRANSITION (actor matches the story role) ─────
    const logs = await fetchCapaAuditLogs(capId, auditStart);
    const creates = logs.filter((l) => l.action === "CREATE");
    const transitions = logs
      .filter((l) => l.action === "TRANSITION")
      .sort((a, b) => new Date(a.operated_at).getTime() - new Date(b.operated_at).getTime());
    expect(creates).toHaveLength(1);
    expect(creates[0].operated_by).toBe("engineer");
    expect(transitions).toHaveLength(8);
    const expectedTransitions: [string, string, string][] = [
      ["D1_TEAM", "D2_DESCRIPTION", "engineer"],
      ["D2_DESCRIPTION", "D3_INTERIM", "engineer"],
      ["D3_INTERIM", "D4_ROOT_CAUSE", "engineer"],
      ["D4_ROOT_CAUSE", "D5_CORRECTION", "engineer"],
      ["D5_CORRECTION", "D6_VERIFICATION", "engineer"],
      ["D6_VERIFICATION", "D7_PREVENTION", "engineer"],
      ["D7_PREVENTION", "D7_COMPLETED", "engineer"],
      ["D7_COMPLETED", "D8_GATE_PENDING", "manager"],
    ];
    for (let i = 0; i < 8; i++) {
      expect(transitions[i].changed_fields.old_status).toBe(expectedTransitions[i][0]);
      expect(transitions[i].changed_fields.new_status).toBe(expectedTransitions[i][1]);
      expect(transitions[i].operated_by).toBe(expectedTransitions[i][2]);
    }
  });

  test("D4 verification subflow: passed does not increment retry_count (base case)", async ({ browser }) => {
    test.setTimeout(180000);
    test.skip(noLlmCreds(), "requires LLM credentials");

    const { page, context, capId } = await createCapaAndAdvanceToD4(browser, D4_BASE_DOC_NO);

    const engineerPw = await accountPassword("engineer");
    const token = await loginForToken("engineer", engineerPw);
    const api = await authedApi(token);

    async function fetchCapa(id: string) {
      const r = await api.get(`/capa/${id}`);
      expect(r.status).toBe(200);
      return r.data as any;
    }

    async function setCurrentRootCause(text: string) {
      const d4 = page.locator("textarea").first();
      await d4.fill(text);
      await d4.evaluate((el: any) => el.blur());
    }

    async function openVerificationForm() {
      await page.locator('[data-e2e="d4-verification-new"]').click();
    }

    async function fillVerificationDetail() {
      await page.locator('[data-e2e="verification-method"] .ant-select-selector').click();
      await page.locator('.ant-select-dropdown:visible .ant-select-item-option-content')
        .filter({ hasText: /Measurement|Measurement/i }).first().click();
      await page.locator('[data-e2e="verification-result"] textarea')
        .fill("Measured hole 8.12mm out of tolerance, locating pin worn 0.07mm");
    }

    function verificationItems(rootCause: string) {
      return page.locator('[data-e2e^="verification-item-"]').filter({ hasText: rootCause });
    }

    async function saveDraft(rootCause: string) {
      await page.locator('[data-e2e="verify-save-draft"]').click();
      const item = verificationItems(rootCause);
      await expect(item).toHaveCount(1);
      await expect(item.locator('[data-e2e^="verification-conclusion-"]'))
        .toContainText(/Draft|Draft|Pending/i, { timeout: 10000 });
    }

    async function submitFail(rootCause: string) {
      const pendingItem = verificationItems(rootCause).filter({ has: page.locator('[data-e2e^="verify-fail-"]') });
      await expect(pendingItem).toHaveCount(1);
      await pendingItem.locator('[data-e2e^="verify-fail-"]').click();
      const failedItem = verificationItems(rootCause).filter({ hasText: /Failed|Nicht bestanden/i });
      await expect(failedItem).toHaveCount(1);
      await expect(failedItem.locator('[data-e2e^="verify-pass-"]')).toHaveCount(0);
    }

    async function submitPass(rootCause: string) {
      await page.locator('[data-e2e="verify-pass"]').click();
      const passedItem = verificationItems(rootCause)
        .filter({ hasText: /Passed|Passed/i })
        .filter({ hasNotText: /Failed|Nicht bestanden/i });
      await expect(passedItem).toHaveCount(1);
    }

    // Root cause A: save draft -> retry_count does not increase.
    const rootCauseA = "Root cause A: worn locating pin leads to oversized hole";
    await setCurrentRootCause(rootCauseA);
    await openVerificationForm();
    await fillVerificationDetail();
    await saveDraft(rootCauseA);
    let capa = await fetchCapa(capId);
    expect(capa.d4_retry_count).toBe(0);

    // Root cause A: submit failed -> retry_count = 1; a failed record can no longer be changed to passed.
    await submitFail(rootCauseA);
    capa = await fetchCapa(capId);
    expect(capa.d4_retry_count).toBe(1);

    // Root cause A: add a passed verification -> retry_count stays 1 (passed does not increase it).
    await openVerificationForm();
    await fillVerificationDetail();
    await submitPass(rootCauseA);
    await expect(verificationItems(rootCauseA)).toHaveCount(2);
    capa = await fetchCapa(capId);
    expect(capa.d4_retry_count).toBe(1);

    // Advance to D5: no threshold warning (retry_count < 3）。
    const advanceResponsePromise = page.waitForResponse(
      (res) => res.url().includes(`/api/capa/${capId}/advance`) && res.request().method() === "POST"
    );
    await page.locator('[data-e2e="capa-advance"]').click();
    const advanceRes = await advanceResponsePromise;
    expect(advanceRes.ok()).toBeTruthy();
    const advanceBody = await advanceRes.json();
    expect(advanceBody.capa.status).toBe("D5_CORRECTION");
    expect(advanceBody.capa.d4_retry_count).toBe(1);
    expect(advanceBody.warning).toBeNull();

    await context.close();
  });

  test("D4 verification subflow: threshold warning at retry_count >= 3", async ({ browser }) => {
    test.setTimeout(180000);
    test.skip(noLlmCreds(), "requires LLM credentials");

    const { page, context, capId } = await createCapaAndAdvanceToD4(browser, D4_SUBFLOW_DOC_NO);

    const engineerPw = await accountPassword("engineer");
    const token = await loginForToken("engineer", engineerPw);
    const api = await authedApi(token);

    async function fetchCapa(id: string) {
      const r = await api.get(`/capa/${id}`);
      expect(r.status).toBe(200);
      return r.data as any;
    }

    async function setCurrentRootCause(text: string) {
      const d4 = page.locator("textarea").first();
      await d4.fill(text);
      await d4.evaluate((el: any) => el.blur());
    }

    async function openVerificationForm() {
      await page.locator('[data-e2e="d4-verification-new"]').click();
    }

    async function fillVerificationDetail() {
      await page.locator('[data-e2e="verification-method"] .ant-select-selector').click();
      await page.locator('.ant-select-dropdown:visible .ant-select-item-option-content')
        .filter({ hasText: /Measurement|Measurement/i }).first().click();
      await page.locator('[data-e2e="verification-result"] textarea')
        .fill("Measured hole 8.12mm out of tolerance, locating pin worn 0.07mm");
    }

    function verificationItems(rootCause: string) {
      return page.locator('[data-e2e^="verification-item-"]').filter({ hasText: rootCause });
    }

    async function saveDraft(rootCause: string) {
      await page.locator('[data-e2e="verify-save-draft"]').click();
      const item = verificationItems(rootCause);
      await expect(item).toHaveCount(1);
      await expect(item.locator('[data-e2e^="verification-conclusion-"]'))
        .toContainText(/Draft|Draft|Pending/i, { timeout: 10000 });
    }

    async function submitFail(rootCause: string) {
      const pendingItem = verificationItems(rootCause).filter({ has: page.locator('[data-e2e^="verify-fail-"]') });
      await expect(pendingItem).toHaveCount(1);
      await pendingItem.locator('[data-e2e^="verify-fail-"]').click();
      const failedItem = verificationItems(rootCause).filter({ hasText: /Failed|Nicht bestanden/i });
      await expect(failedItem).toHaveCount(1);
      await expect(failedItem.locator('[data-e2e^="verify-pass-"]')).toHaveCount(0);
    }

    async function submitPass(rootCause: string) {
      await page.locator('[data-e2e="verify-pass"]').click();
      const passedItem = verificationItems(rootCause)
        .filter({ hasText: /Passed|Passed/i })
        .filter({ hasNotText: /Failed|Nicht bestanden/i });
      await expect(passedItem).toHaveCount(1);
    }

    // Threshold root cause A: submit failed -> retry_count = 1.
    const rootCauseA = "Threshold root cause A: worn locating pin leads to oversized hole";
    await setCurrentRootCause(rootCauseA);
    await openVerificationForm();
    await fillVerificationDetail();
    await saveDraft(rootCauseA);
    let capa = await fetchCapa(capId);
    expect(capa.d4_retry_count).toBe(0);

    await submitFail(rootCauseA);
    capa = await fetchCapa(capId);
    expect(capa.d4_retry_count).toBe(1);

    // Threshold root cause B: failed row -> retry_count = 2.
    const rootCauseB = "Threshold root cause B: fixture repeat positioning error";
    await setCurrentRootCause(rootCauseB);
    await openVerificationForm();
    await fillVerificationDetail();
    await saveDraft(rootCauseB);
    await submitFail(rootCauseB);
    capa = await fetchCapa(capId);
    expect(capa.d4_retry_count).toBe(2);

    // Threshold root cause C: failed row -> retry_count = 3 (threshold reached).
    const rootCauseC = "Threshold root cause C: coolant temperature fluctuation";
    await setCurrentRootCause(rootCauseC);
    await openVerificationForm();
    await fillVerificationDetail();
    await saveDraft(rootCauseC);
    await submitFail(rootCauseC);
    capa = await fetchCapa(capId);
    expect(capa.d4_retry_count).toBe(3);

    // Threshold root cause D: passed directly -> no increase; the following advance triggers the threshold warning.
    const rootCauseD = "Threshold root cause D: tool wear compensation not effective";
    await setCurrentRootCause(rootCauseD);
    await openVerificationForm();
    await fillVerificationDetail();
    await submitPass(rootCauseD);

    const advanceResponsePromise = page.waitForResponse(
      (res) => res.url().includes(`/api/capa/${capId}/advance`) && res.request().method() === "POST"
    );
    await page.locator('[data-e2e="capa-advance"]').click();
    const advanceRes = await advanceResponsePromise;
    expect(advanceRes.ok()).toBeTruthy();
    const advanceBody = await advanceRes.json();
    expect(advanceBody.capa.status).toBe("D5_CORRECTION");
    expect(advanceBody.capa.d4_retry_count).toBe(3);
    expect(advanceBody.warning).toContain("escalation recommended");

    // UI side advanceCAPA() shows the warning as message.warning.
    await expect(page.locator(".ant-message").getByText("escalation recommended")).toBeVisible({ timeout: 5000 });

    await context.close();
  });
});
