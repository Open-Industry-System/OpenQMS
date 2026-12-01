// P1-3 Fix: the spec lives in specs/m1-core/, the fixture in fixtures/, so the relative path is ../../fixtures/
import {
  test, expect, loginAs, goToCapa, noLlmCreds, capaIdFor, shFactoryId,
  loginForToken, E2E_API_BASE_URL, accountPassword, playwright,
  D3_CAPA_DOC_NO_UNIMPORTED, D3_CAPA_DOC_NO_REPORTED, D3_CAPA_DOC_NO_EXEC_FORM,
  D3_CAPA_DOC_NO_VIEWER, D3_CAPA_DOC_NO_NOCREDS, D3_CAPA_DOC_NO_CROSSFACTORY,
} from '../../fixtures/d3-containment';
import type { APIRequestContext } from '@playwright/test';

test.describe('D3 containment', () => {
  // P1-4 Fix: remove the describe-level skip so the no-credential negative test runs without LLM;
  // tests that need a done report each call test.skip(noLlmCreds()).

  test('D3 containment main flow', async ({ page, browser, authedRequest, capaId }) => {
    test.setTimeout(120_000);
    // main flow needs LLM generation done report + advice
    test.skip(noLlmCreds(), 'No AI credentials');
    // P2-1 Fix: fixed audit time window; ±5s tolerance for slight clock skew between browser and DB container.
    const auditStart = new Date(Date.now() - 5_000).toISOString();
    // 1. engineer D2→D3(the capaId fixture already resolved document_no->UUID)
    await loginAs(page, 'engineer');
    await goToCapa(page, capaId);  // access by UUID directly (route has no document_no redirect)
    await expect(page.locator('[data-e2e=capa-status]')).toHaveText('D2_DESCRIPTION');
    await page.click('[data-e2e=capa-advance]');
    await expect(page.locator('[data-e2e=capa-status]')).toHaveText('D3_INTERIM');

    // 2. import → 200 + run + 4 type snapshot + report_status='done'
    const importResp = await authedRequest.post(`${E2E_API_BASE_URL}/capa/${capaId}/d3/import`, {data:{snapshot_types:['inventory','shipment','iqc','spc']}});
    expect(importResp.status()).toBe(200);
    const importJson = await importResp.json();
    expect(importJson.report_status).toBe('done');
    expect(importJson.run_id).toBeDefined();

    // 3. report has all 5 items + risk_level∈{high,medium,low} + status='done' + real customer name
    const reportResp = await authedRequest.get(`${E2E_API_BASE_URL}/capa/${capaId}/d3/report`);
    expect(reportResp.status()).toBe(200);
    const report = await reportResp.json();
    expect(report.status).toBe('done');
    expect(['high','medium','low']).toContain(report.risk_level);
    expect(report.batches).toBeDefined();
    expect(report.impact_qty).toBeDefined();
    expect(report.customer_impact).toBeDefined();
    expect(report.time_window).toBeDefined();
    expect(report.risk_floor).toBeDefined();
    // real customer name (not customer_0X)
    if (report.customer_impact.length > 0) {
      expect(report.customer_impact[0].customer_name).not.toMatch(/^customer_\d+$/);
    }

    // 4. advice → list not empty + advice_type in enum + source_provenance not empty + target_batch_refs contract
    const adviceResp = await authedRequest.post(`${E2E_API_BASE_URL}/capa/${capaId}/d3/advice`);
    expect(adviceResp.status()).toBe(200);
    const advice = await adviceResp.json();
    expect(advice.advice.length).toBeGreaterThan(0);
    const a = advice.advice[0];
    expect(['recall','isolate','notify_customer','strict_inspection','alternative']).toContain(a.advice_type);
    expect(a.source_provenance.length).toBeGreaterThan(0);
    expect(a.source_provenance[0].record_key).toBeDefined();  // record_key never empty
    // P2-2 Fix: when target_batch_refs is not null, verify each reference belongs to report.batches[].batch_key
    const batchKeys = new Set((report.batches || []).map((b: any) => b.batch_key));
    if (a.target_batch_refs) {
      for (const ref of a.target_batch_refs) {
        expect(batchKeys.has(ref), `target_batch_refs ${ref} not in report.batches`).toBe(true);
      }
    }

    // 5. adopt 1 item -> read back adoptions adopted
    const adviceId = a.advice_id;
    const adoptResp = await authedRequest.post(`${E2E_API_BASE_URL}/capa/${capaId}/d3/advice/${adviceId}/decision`, {data:{decision:'adopted',adopted_text:'Recall batch'}});
    expect(adoptResp.status()).toBe(200);
    const adoptionsResp = await authedRequest.get(`${E2E_API_BASE_URL}/capa/${capaId}/d3/adoptions`);
    const adoptions = await adoptionsResp.json();
    expect(adoptions.some((x: any) => x.advice_id === adviceId && x.decision === 'adopted')).toBe(true);

    // 6. record execution -> read back executions
    const execResp = await authedRequest.post(`${E2E_API_BASE_URL}/capa/${capaId}/d3/execution`, {data:{source:'manual',measure_text:'Manual quarantine location A',result_status:'in_progress'}});
    expect(execResp.status()).toBe(200);
    const execJson = await execResp.json();
    const execId = execJson.execution_id;
    const execsResp = await authedRequest.get(`${E2E_API_BASE_URL}/capa/${capaId}/d3/executions`);
    const execs = await execsResp.json();
    expect(execs.some((x: any) => x.execution_id === execId)).toBe(true);

    // 7. D3→D4 advance succeeded
    await page.click('[data-e2e=capa-advance]');
    await expect(page.locator('[data-e2e=capa-status]')).toHaveText('D4_ROOT_CAUSE');

    // 8. Audit read-back: P1-3 fix - use admin /admin/logs/audit (admin token) and filter by record_id on the client,
    //    not /api/capa/{id}/audit(that endpoint does not exist); fixed start/end, validate every page, no endless loop on errors.
    const adminPw = await accountPassword('admin');
    const adminToken = await loginForToken('admin', adminPw);
    const auditEnd = new Date(Date.now() + 5_000).toISOString();
    let auditPage = 1; const allAuditItems: any[] = [];
    while (true) {
      const auditResp = await authedRequest.get(`${E2E_API_BASE_URL}/admin/logs/audit`, {
        headers: { Authorization: `Bearer ${adminToken}` },
        params: { table_name: 'capa_eightd', page: auditPage, page_size: 200,
                  start: auditStart, end: auditEnd },
      });
      expect(auditResp.status()).toBe(200);
      const auditJson = await auditResp.json();
      expect(Number.isInteger(auditJson.total) && auditJson.total >= 0).toBe(true);
      expect(Array.isArray(auditJson.items)).toBe(true);
      allAuditItems.push(...auditJson.items);
      if (allAuditItems.length >= auditJson.total) break;
      // total An empty page before all rows were fetched violates the paging contract; fail immediately instead of spinning.
      expect(auditJson.items.length, 'audit pagination returned an empty page before total').toBeGreaterThan(0);
      auditPage += 1;
    }
    const actions = allAuditItems.filter((l: any) => l.record_id === capaId).map((l: any) => l.action);
    expect(actions).toContain('D3_DATA_IMPORTED');
    expect(actions).toContain('D3_REPORT_GENERATED');
    expect(actions).toContain('D3_AI_ADVICE_GENERATED');
    expect(actions).toContain('D3_ADVICE_ADOPTED');
    expect(actions).toContain('D3_EXECUTION_RECORDED');
    expect(actions).toContain('TRANSITION');

    // 9. viewer Read-only (P1-4 fix: new browser context + storageState, no second login inside the engineer page)
    const vCtx = await browser.newContext({ storageState: 'e2e/.storage-state/viewer.json' });
    const vPage = await vCtx.newPage();
    await goToCapa(vPage, capaId);
    await expect(vPage.locator('[data-e2e=d3-import-button]')).not.toBeVisible();
    await expect(vPage.locator('[data-e2e=d3-execution-add]')).not.toBeVisible();
    await expect(vPage.locator('[data-e2e=capa-advance]')).not.toBeVisible();
    await vCtx.close();
  });

  test('gate rejects without import', async ({ page, request }) => {
    const capaId = await capaIdFor(request, D3_CAPA_DOC_NO_UNIMPORTED);  // D3_INTERIM not imported
    await loginAs(page, 'engineer');
    await goToCapa(page, capaId);
    await page.click('[data-e2e=capa-advance]');
    await expect(page.locator('text=Containment data must be imported first')).toBeVisible();
    await expect(page.locator('[data-e2e=capa-status]')).toHaveText('D3_INTERIM');  // not advanced
  });

  test('manual execution advances to D4', async ({ page, request }) => {
    test.skip(noLlmCreds(), 'needs LLM credentials to generate the done report (seed stage)');
    const capaId = await capaIdFor(request, D3_CAPA_DOC_NO_REPORTED);  // dedicated CAPA, already done report
    await loginAs(page, 'engineer');
    await goToCapa(page, capaId);
    await page.click('[data-e2e=d3-execution-add]');
    await page.fill('[data-e2e=d3-execution-measure]', 'Manual quarantine location A');
    await page.click('[data-e2e=d3-execution-save]');  // source=manual, none advice
    await page.click('[data-e2e=capa-advance]');
    await expect(page.locator('[data-e2e=capa-status]')).toHaveText('D4_ROOT_CAUSE');  // advancing 003 does not affect 004/005
  });

  test('evidence_refs javascript scheme rejected 422', async ({ page, request }) => {
    test.skip(noLlmCreds(), 'needs LLM credentials to generate done report');
    const capaId = await capaIdFor(request, D3_CAPA_DOC_NO_EXEC_FORM);  // dedicated CAPA (different from the manual test)
    await loginAs(page, 'engineer');
    await goToCapa(page, capaId);
    await page.click('[data-e2e=d3-execution-add]');
    await page.fill('[data-e2e=d3-execution-measure]', 't');
    await page.fill('[data-e2e=d3-execution-evidence-url]', 'javascript:alert(1)');
    await page.click('[data-e2e=d3-execution-save]');
    await expect(page.locator('text=invalid url scheme')).toBeVisible();  // 422 passed through
  });

  test('cross-factory advice decision 404', async ({ request }) => {
    test.skip(noLlmCreds(), 'needs LLM credentials to generate advice');
    // P1-4 Fix: use the dedicated 007 CAPA (seed already generated done report + advice) instead of reusing 003 manual (advice generation fails after manual D4 advance)
    const capaId = await capaIdFor(request, D3_CAPA_DOC_NO_CROSSFACTORY);
    // engineer(DC factory) take the one already generated by seed advice
    const engPw = await accountPassword('engineer');
    const engToken = await loginForToken('engineer', engPw);
    const engReq = await playwright.request.newContext({
      baseURL: E2E_API_BASE_URL,
      extraHTTPHeaders: { Authorization: `Bearer ${engToken}` },
    });
    const adviceResp = await engReq.get(`${E2E_API_BASE_URL}/capa/${capaId}/d3/advice`);
    expect(adviceResp.status()).toBe(200);  // advice must exist (generated by 007 seed)
    const adviceJson = await adviceResp.json();
    const adviceId = adviceJson.advice?.[0]?.advice_id;
    await engReq.dispose();
    // P1-4 Fix: advice generation failure must assert (no dynamic skip that hides regressions)
    expect(adviceId, 'advice not generated (did generate_advice fail in the seed stage?)').toBeTruthy();

    // groupadmin pass the SH factory UUID explicitly as ?factory_id query parameter (default effective factory None)
    const groupPw = await accountPassword('groupadmin');
    const groupToken = await loginForToken('groupadmin', groupPw);
    const shFactory = await shFactoryId(request);
    const crossReq = await playwright.request.newContext({
      baseURL: E2E_API_BASE_URL,
      extraHTTPHeaders: { Authorization: `Bearer ${groupToken}` },
    });
    // P1-3 Fix: factory_id goes as query parameter (not header); groupadmin switches to the SH factory view to access the DC factory capa → 404
    const resp = await crossReq.post(`${E2E_API_BASE_URL}/capa/${capaId}/d3/advice/${adviceId}/decision?factory_id=${shFactory}`, {data:{decision:'adopted',adopted_text:'t'}});
    expect(resp.status()).toBe(404);  // cross-factory (SH factory view accessing a DC factory capa)
    await crossReq.dispose();
  });

  test('viewer read-only on D3 panel', async ({ browser, request }) => {
    test.skip(noLlmCreds(), 'needs LLM credentials to generate done report');
    const capaId = await capaIdFor(request, D3_CAPA_DOC_NO_VIEWER);  // dedicated CAPA (005 has only a done report, no advice/adoption)
    // P1-4 Fix: new browser context + storageState (no second login inside the engineer page)
    const ctx = await browser.newContext({ storageState: 'e2e/.storage-state/viewer.json' });
    const page = await ctx.newPage();
    await goToCapa(page, capaId);
    // P2-1 Fix: 005 has no advice/adoption; assert report/snapshot are visible read-only + all write buttons hidden (matches the read-only permission goal)
    // P1-3 Fix: a comma selector matched several elements and triggered strict-mode errors - assert each card separately (single element)
    await expect(page.locator('[data-e2e=d3-snapshot-card-inventory]')).toBeVisible();
    await expect(page.locator('[data-e2e=d3-snapshot-card-shipment]')).toBeVisible();
    await expect(page.locator('[data-e2e=d3-import-button]')).toBeHidden();
    await expect(page.locator('[data-e2e=d3-execution-add]')).toBeHidden();
    await expect(page.locator('[data-e2e=capa-advance]')).toBeHidden();
    await ctx.close();
  });

  test('no creds: advice endpoint 422 blocked + import still 200 blocked', async ({ request }) => {
    // P1-4 Fix: use the dedicated D3_INTERIM CAPA (006), independent of the main flow capaId (main flow stays at D2 when skipped without credentials)
    // skip positive condition: run this test without credentials (hasLLM=false); with credentials skip
    if (!noLlmCreds()) test.skip(true, 'this test only runs in environments without LLM credentials');
    const capaId = await capaIdFor(request, D3_CAPA_DOC_NO_NOCREDS);
    const engPw = await accountPassword('engineer');
    const engToken = await loginForToken('engineer', engPw);
    const req = await playwright.request.newContext({
      baseURL: E2E_API_BASE_URL,
      extraHTTPHeaders: { Authorization: `Bearer ${engToken}` },
    });
    const imp = await req.post(`${E2E_API_BASE_URL}/capa/${capaId}/d3/import`);
    expect(imp.status()).toBe(200); expect(await imp.json()).toMatchObject({report_status:'blocked'});
    const adv = await req.post(`${E2E_API_BASE_URL}/capa/${capaId}/d3/advice`);
    expect(adv.status()).toBe(422); expect((await adv.json()).detail.blocked).toBe(true);
    await req.dispose();
  });
});
