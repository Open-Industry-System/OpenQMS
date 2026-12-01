import { test as base, Page, APIRequestContext } from '@playwright/test';
import * as playwright from 'playwright';
import { readFileSync } from 'fs';
import path from 'path';
// reuse the existing auth fixture (loginAs reads real passwords from seed-state)+ API helpers
import { loginAs } from './auth';
import { loginForToken, E2E_API_BASE_URL } from '../helpers/api-client';

// P1-4 Fix: each state-changing test gets its own CAPA (7 in total), so a manual D4 advance does not break the others
export const D3_CAPA_DOC_NO = '8D-E2E-D3-001';            // main flow (D2_DESCRIPTION -> advance to D3)
export const D3_CAPA_DOC_NO_UNIMPORTED = '8D-E2E-D3-002';  // gate rejection test (D3_INTERIM, not imported)
export const D3_CAPA_DOC_NO_REPORTED = '8D-E2E-D3-003';   // manual execution advance to D4 (D3_INTERIM + done report)
export const D3_CAPA_DOC_NO_EXEC_FORM = '8D-E2E-D3-004';  // invalid URL 422 test (D3_INTERIM + done report)
export const D3_CAPA_DOC_NO_VIEWER = '8D-E2E-D3-005';     // viewer read-only test (D3_INTERIM + done report)
export const D3_CAPA_DOC_NO_NOCREDS = '8D-E2E-D3-006';    // negative test without credentials (D3_INTERIM)
export const D3_CAPA_DOC_NO_CROSSFACTORY = '8D-E2E-D3-007'; // cross-factory test (D3_INTERIM + done report + advice)
export const D3_MATERIAL_CODE = 'DC-DC-100-E2E';

// read hasLLM from e2e-env.json (written by global.setup.ts) instead of querying a non-existent endpoint
export function noLlmCreds(): boolean {
  const envPath = path.resolve(process.cwd(), 'e2e/.storage-state/e2e-env.json');
  try {
    const env = JSON.parse(readFileSync(envPath, 'utf-8'));
    return !env.hasLLM;
  } catch (_err) {
    return true;  // not readable -> treat as no credentials (skip)
  }
}

type D3Fixtures = {
  capaId: string;            // real UUID (resolved from document_no)
  authedRequest: APIRequestContext;  // with engineer token request
};

export const test = base.extend<D3Fixtures>({
  // P1-3 Fix: resolve document_no -> UUID. The CAPA list API has no document_no query parameter (it would be ignored)
  // and returns only the first 20 rows by default; request page_size=1000 and filter by document_no on the client.
  capaId: async ({ request }, provide) => {
    await provide(await capaIdFor(request, D3_CAPA_DOC_NO));
  },
  // request with engineer token (loginForToken fetches a real token)
  authedRequest: async ({ playwright }, provide) => {
    const { accountPassword } = await import('./seed-state');
    const pw = await accountPassword('engineer');
    const token = await loginForToken('engineer', pw);
    const ctx = await playwright.request.newContext({
      baseURL: E2E_API_BASE_URL,
      extraHTTPHeaders: { Authorization: `Bearer ${token}` },
    });
    await provide(ctx);
    await ctx.dispose();
  },
});

// P1-3 Fix: document_no -> UUID helper (page_size=1000 with client filter, the CAPA list has no document_no parameter)
export async function capaIdFor(request: APIRequestContext, docNo: string): Promise<string> {
  const { accountPassword } = await import('./seed-state');
  const pw = await accountPassword('engineer');
  const token = await loginForToken('engineer', pw);
  const resp = await request.get(`${E2E_API_BASE_URL}/capa`, {
    headers: { Authorization: `Bearer ${token}` },
    params: { page: 1, page_size: 1000 },
  });
  const json = await resp.json();
  const item = (json.items || []).find((c: any) => c.document_no === docNo);
  if (!item) throw new Error(`[d3] seed CAPA ${docNo} not found, run first seed_e2e`);
  return item.report_id;
}

// P1-3 Fix: groupadmin has effective factory None by default; cross-factory tests must pass the SH factory UUID explicitly.
// groupadmin linked to [DC-FACT-E2E, SH-FACT-E2E]; take the SH factory UUID here to switch the factory view.
export async function shFactoryId(_request: APIRequestContext): Promise<string> {
  const { getSeedState } = await import('./seed-state');
  const state = await getSeedState();
  const sh = state.factories.find((f) => f.code === 'SH-FACT-E2E');
  if (!sh) throw new Error('[d3] SH-FACT-E2E factory not seed');
  return sh.id;
}

export const expect = test.expect;
export { loginAs };

// re-export for direct import by specs (avoids importing several files)
export { loginForToken, E2E_API_BASE_URL } from '../helpers/api-client';
export { accountPassword } from './seed-state';
export { playwright };

// goToCapa access by UUID directly (route /capa/:id takes a UUID, no document_no redirect contract)
export async function goToCapa(page: Page, capaId: string): Promise<void> {
  await page.goto(`/capa/${capaId}`);
  await page.waitForLoadState('networkidle');
}
