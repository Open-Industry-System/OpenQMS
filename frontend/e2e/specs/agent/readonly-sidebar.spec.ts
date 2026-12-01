import { test, expect, type Page, type Locator, type Route, type APIResponse } from '@playwright/test';

const scenario = process.env.AGENT_BROWSER_SCENARIO!;
const report = process.env.AGENT_BROWSER_REPORT!;
const reportB = process.env.AGENT_BROWSER_REPORT_B!;
const taskId = process.env.AGENT_BROWSER_TASK!;
const backend = process.env.AGENT_BACKEND_URL!;
const nonce = process.env.AGENT_HARNESS_NONCE!;
const login = JSON.parse(process.env.AGENT_BROWSER_LOGIN!);

async function fixture(page: Page, action: string, body: object = {}) {
  const response = await page.request.post(`${backend}/__agent_acceptance/${action}`, {
    headers: { 'X-Acceptance-Nonce': nonce, 'X-Tenant-ID': process.env.AGENT_BROWSER_TENANT! }, data: body,
  });
  expect(response.ok(), `owned fixture ${action}`).toBeTruthy();
  return response.json();
}
async function open(page: Page) {
  await page.getByRole('button', { name: 'Agent Task', exact: true }).click();
  await expect(page.getByRole('combobox', { name: 'Select task' })).toBeVisible();
}
async function selectA(page: Page) {
  await open(page);
  const chooser = page.getByRole('combobox', { name: 'Select task' });
  await expect(chooser.locator(`option[value="${taskId}"]`)).toBeAttached();
  await chooser.selectOption(taskId);
  await expect(page.getByRole('link', { name: `Target report ${report}` })).toBeVisible();
}
async function sequences(page: Page) {
  return page.getByTestId('agent-activity-window').locator(':scope > li').evaluateAll(
    rows => rows.map(row => Number(row.getAttribute('data-sequence'))));
}
const range = (first: number, last: number) => Array.from({ length: last - first + 1 }, (_, i) => i + first);

async function sourceGeometry(row: Locator, activity: Locator, sources: { receipt_id: string; projection_digest: string }[], label: string) {
  expect(sources).toHaveLength(2);
  for (const source of sources) {
    expect(source.projection_digest).toMatch(/^[0-9a-f]{64}$/);
    const sourceRow = row.getByText(`Read credentials ${source.receipt_id}`, { exact: true }).locator('..');
    const digest = sourceRow.getByText(`Summary ${source.projection_digest}`, { exact: true });
    await expect(digest).toBeVisible();
    const size = await digest.evaluate(element => ({ client: element.clientWidth, scroll: element.scrollWidth }));
    console.log(`${label} digest geometry ${JSON.stringify(size)}`);
    expect.soft(size.scroll, `${label} full source digest fits its available width`).toBeLessThanOrEqual(size.client);
  }
  const size = await activity.evaluate(element => ({ client: element.clientWidth, scroll: element.scrollWidth }));
  console.log(`${label} activity geometry ${JSON.stringify(size)}`);
  expect.soft(size.scroll, `${label} activity fits its available width`).toBeLessThanOrEqual(size.client);
}

// One parametrized pytest invocation = one actual browser test; no skipped
// scenarios, shared global setup or mocked product responses.
test(`actual readonly sidebar ${scenario}`, async ({ page, context }) => {
  const origins = new Set([new URL(backend).origin, new URL(process.env.AGENT_BROWSER_URL!).origin]);
  await context.route('**/*', route => {
    const url = route.request().url();
    if (url.startsWith('data:') || origins.has(new URL(url).origin)) return route.continue();
    return route.abort(); // no external sites, model or provider calls
  });
  await context.addInitScript(({ token, refresh, tenant }) => {
    localStorage.setItem('access_token', token);
    localStorage.setItem('refresh_token', refresh);
    localStorage.setItem('tenant_slug', tenant);
    localStorage.setItem('i18nextLng', 'zh');
  }, { token: login.access_token, refresh: login.refresh_token, tenant: process.env.AGENT_BROWSER_TENANT! });
  let observeWindow: ((route: Route, response: APIResponse) => Promise<void>) | undefined;
  if (scenario === 'window') {
    // Intercept even polls started before fixture mutation, using real responses.
    await page.route(`**/api/agent/tasks/${taskId}/activity?**`, async route => {
      const response = await route.fetch();
      if (observeWindow) await observeWindow(route, response);
      else await route.fulfill({ response });
    });
  }
  const authMe = page.waitForResponse(r => r.url().includes('/api/auth/me') && r.status() === 200);
  await page.goto(`/capa/${report}`);
  await authMe; // real frontend AuthMe + current permissions after actual login
  await selectA(page);
  const activity = page.getByRole('region', { name: 'Task activity' });

  if (scenario.startsWith('race-')) {
    const winner = scenario.slice('race-'.length);
    const outcome = await fixture(page, 'race', { winner });
    expect(outcome.task_status).toBe(winner === 'append' ? 'ready' : 'completed');
    await expect(activity.getByText(`Task status ${outcome.task_status}`, { exact: true })).toBeVisible();
    if (winner === 'append') {
      await expect(activity.getByText('real racing new instruction', { exact: true })).toBeVisible();
      await expect(activity.getByText('Queued', { exact: true })).toBeVisible();
      await expect(activity.getByText(/Current run .* · active/)).toBeVisible();
    } else {
      await expect(activity.getByText('real racing new instruction', { exact: true })).toHaveCount(0);
      await expect(activity.getByText(/Current run .* · completed/)).toBeVisible();
    }
    return;
  }
  if (scenario.startsWith('authority-')) {
    await expect(page.getByRole('heading', { name: 'Read-only analysis result' })).toBeVisible();
    await expect(activity.getByText(/D4 verification metadata/)).toBeVisible();
    const denied = page.waitForResponse(r => r.url().includes(`/api/agent/tasks/${taskId}/activity`)
      && [401,403,404].includes(r.status()));
    await fixture(page, 'withdraw', { change: scenario.slice('authority-'.length) });
    await denied;
    await expect(activity).toHaveCount(0);
    await expect(page.getByTestId('agent-activity-window')).toHaveCount(0);
    await expect(page.getByRole('heading', { name: 'Read-only analysis result' })).toHaveCount(0);
    await expect(page.getByText(/D4 verification metadata/)).toHaveCount(0);
    return;
  }
  if (scenario === 'window') {
    await expect.poll(() => sequences(page)).toEqual(range(1,100));
    let secondReached!: () => void;
    const secondPending = new Promise<void>(resolve => { secondReached = resolve; });
    let releaseSecond!: () => void;
    const released = new Promise<void>(resolve => { releaseSecond = resolve; });
    const observed: { watermark: number; sequences: number[]; history: boolean }[] = [];
    let cycle = 0;
    observeWindow = async (route, response) => {
      const url = new URL(route.request().url());
      const history = url.searchParams.has('before_sequence');
      const body = await response.json();
      observed.push({ watermark: body.window_end_sequence, sequences: body.items.map((i: {sequence:number}) => i.sequence), history });
      if (!history && cycle === 0 && body.window_end_sequence === 110) {
        cycle = 1;
        expect(body.window_end_sequence).toBe(110);
        expect(body.items.map((i: {sequence:number}) => i.sequence)).toEqual(range(61,110));
        await fixture(page, 'seed', { target: 111 }); // interpage actual commit
      } else if (history && cycle === 1 && url.searchParams.get('window_end_sequence') === '110') {
        expect(url.searchParams.get('window_end_sequence')).toBe('110');
        expect(body.window_end_sequence).toBe(110);
        expect(body.items.map((i: {sequence:number}) => i.sequence)).toEqual(range(11,60));
        secondReached();
        await released;
        cycle = 2;
      }
      await route.fulfill({ response });
    };
    // Real appends commit individually; establish the last complete window first.
    await fixture(page, 'seed', { target: 109 });
    await expect.poll(() => sequences(page)).toEqual(range(10,109));
    const firstLatest = page.waitForResponse(async response => {
      const url = new URL(response.url());
      return url.pathname === `/api/agent/tasks/${taskId}/activity`
        && !url.searchParams.has('before_sequence') && response.status() === 200
        && (await response.json()).window_end_sequence === 110;
    });
    await fixture(page, 'seed', { target: 110 });
    await firstLatest; // Observe the real poll while its history response stays held.
    await secondPending;
    await expect.poll(() => sequences(page)).toEqual(range(10,109)); // no partial latest publication
    releaseSecond();
    await expect.poll(() => sequences(page)).toEqual(range(11,110));
    expect((await sequences(page)).filter(n => n>=51 && n<=60)).toEqual(range(51,60));
    await page.unroute(`**/api/agent/tasks/${taskId}/activity?**`);
    let failedSecond!: () => void;
    const failed = new Promise<void>(resolve => { failedSecond = resolve; });
    let failureTime = 0;
    let retriedLatestTime = 0;
    let abortOnce = true;
    await page.route(`**/api/agent/tasks/${taskId}/activity?**`, async route => {
      const url = new URL(route.request().url());
      const response = await route.fetch();
      if (url.searchParams.has('before_sequence') && abortOnce) {
        abortOnce = false;
        failureTime = Date.now();
        await route.abort('failed'); // fail only after a real successful second read
        failedSecond();
      } else {
        if (!url.searchParams.has('before_sequence') && failureTime) retriedLatestTime = Date.now();
        await route.fulfill({ response });
      }
    });
    await failed;
    await expect(page.getByText('Connection lost, retrying')).toBeVisible();
    await expect(page.getByTestId('agent-activity-window')).toHaveCount(0); // old body withdrawn too
    await expect.poll(() => sequences(page), { timeout: 10000 }).toEqual(range(12,111));
    expect(retriedLatestTime - failureTime).toBeGreaterThanOrEqual(4900);
    expect(observed.some(r => r.history && r.watermark===110)).toBeTruthy();
    return;
  }

  // Closing the UI does not stop the actual independent OS plugin process.
  await fixture(page, 'start', { hold: true, checkpoint: true });
  await page.getByRole('button', { name: 'Close task sidebar' }).click();
  await expect(page.getByTestId('agent-activity-window')).toHaveCount(0);
  await fixture(page, 'release');
  const first = await fixture(page, 'join');
  expect(first.code).toBe(0);
  expect(first.contexts).toEqual([200,200]);
  await open(page);
  await expect(page.getByRole('heading', { name: 'Read-only analysis result' })).toBeVisible();
  // Lifespan-off recommendation features are outside this acceptance scope.
  // Wait for real background notices to expire; never fabricate/hide responses.
  await expect(page.locator('.ant-message-notice')).toHaveCount(0, { timeout: 10000 });
  // Measure real source values returned by the authenticated product APIs.
  const headers = { Authorization: `Bearer ${login.access_token}`, 'X-Tenant-ID': process.env.AGENT_BROWSER_TENANT! };
  const resultResponse = await page.request.get(`${backend}/api/agent/tasks/${taskId}/results/${first.output.result_id}`, { headers });
  const checkpointResponse = await page.request.get(`${backend}/api/agent/tasks/${taskId}/checkpoints/${first.output.checkpoint_id}`, { headers });
  expect(resultResponse.status()).toBe(200);
  expect(checkpointResponse.status()).toBe(200);
  const resultRow = activity.locator('li[data-sequence]').filter({ has: page.getByRole('heading', { name: 'Read-only analysis result', exact: true }) });
  const checkpointRow = activity.locator('li[data-sequence]').filter({ has: page.getByRole('heading', { name: `Read-only checkpoint ${first.output.checkpoint_id}`, exact: true }) });
  await sourceGeometry(resultRow, activity, (await resultResponse.json()).sources, 'result');
  await sourceGeometry(checkpointRow, activity, (await checkpointResponse.json()).sources, 'checkpoint');
  await page.getByRole('heading', { name: 'Read-only analysis result' }).scrollIntoViewIfNeeded();
  await page.screenshot({ path: '/tmp/openqms_r3_sidebar_verified.png' });
  await page.getByRole('heading', { name: `Read-only checkpoint ${first.output.checkpoint_id}` }).scrollIntoViewIfNeeded();
  await page.screenshot({ path: '/tmp/openqms_r3_sidebar_checkpoint_verified.png' });
  await page.getByRole('link', { name: `Target report ${report}` }).click();
  await expect(page).toHaveURL(new RegExp(`/capa/${report}$`));
  await page.getByRole('button', { name: 'Close task sidebar' }).click();
  // Real SPA navigation and real factory/product-line selectors retain Task A.
  await page.locator('[data-e2e="factory-switcher"]').click();
  await page.locator('.ant-select-item-option').filter({ hasText: 'Browser second factory' }).click();
  await page.locator('.ant-layout-header .ant-select').nth(1).click();
  await page.locator('.ant-select-item-option').filter({ hasText: 'Browser second product line' }).click();
  await page.locator('[data-e2e="menu-capa"]').click();
  await page.locator('[data-e2e="row-8D-BROWSER-B"]').getByRole('button').click();
  await expect(page).toHaveURL(new RegExp(`/capa/${reportB}$`));
  await open(page);
  await expect(page.getByRole('combobox', { name: 'Select task' })).toHaveValue(taskId);
  await expect(page.getByRole('link', { name: `Target report ${report}` })).toBeVisible();
  expect((await fixture(page, 'state')).tasks).toHaveLength(1);
  await page.getByRole('button', { name: 'Close task sidebar' }).click();
  await page.getByRole('button', { name: 'Create task from this report' }).click();
  await page.getByRole('textbox', { name: 'Initial instruction' }).fill('Explicitly create task for report B');
  const create = page.waitForResponse(r => r.request().method()==='POST' && new URL(r.url()).pathname==='/api/agent/tasks');
  await page.getByRole('button', { name: 'Create task', exact: true }).click();
  const created = await (await create).json();
  expect(created.target_capa_id).toBe(reportB);
  expect(created.task_id).not.toBe(taskId);
  expect((await fixture(page, 'state')).tasks).toHaveLength(2);
  await expect(activity.getByText('Task status ready', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Cancel task' }).click();
  await expect(activity.getByText('Task status cancelled', { exact: true })).toBeVisible();
  await expect(activity.getByText('Queued: receipt not confirmed at termination (does not mean processed)', { exact: true })).toBeVisible();
  await page.getByRole('combobox', { name: 'Select task' }).selectOption(taskId);
  await expect(page.getByRole('button', { name: 'Pause', exact: true })).toBeEnabled();
  // Lost response retry uses the exact original body/key and server single op.
  const controlBodies: string[] = [];
  let lose = true;
  await page.route(`**/api/agent/tasks/${taskId}/control`, async route => {
    controlBodies.push(route.request().postData()!);
    const response = await route.fetch();
    if (lose) { lose = false; await route.abort('failed'); }
    else await route.fulfill({ response });
  });
  await page.getByRole('button', { name: 'Pause', exact: true }).evaluate(button => { (button as HTMLButtonElement).click(); (button as HTMLButtonElement).click(); });
  await expect(page.getByRole('button', { name: 'Retry original control action' })).toBeVisible();
  await page.getByRole('button', { name: 'Retry original control action' }).click();
  await expect(activity.getByText('Task status paused', { exact: true })).toBeVisible();
  expect(controlBodies).toHaveLength(2);
  expect(controlBodies[1]).toBe(controlBodies[0]);
  expect((await fixture(page, 'state')).controls).toBe(1);
  expect((await fixture(page, 'state')).pause_audits).toBe(1);
  await page.unroute(`**/api/agent/tasks/${taskId}/control`);
  await page.getByRole('textbox', { name: 'Append instruction' }).fill('New instruction appended while paused');
  await page.getByRole('button', { name: 'Send instruction' }).click();
  await expect(activity.getByText('New instruction appended while paused', { exact: true })).toBeVisible();
  await expect(activity.getByText('Queued', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Resume', exact: true }).click();
  await expect(activity.getByText('Task status ready', { exact: true })).toBeVisible();
  await fixture(page, 'start', { hold: true });
  await expect(activity.getByText(`Current run ${first.output.run_id} · active`, { exact: true })).toBeVisible();
  // Pause after real first report receipt, before its dependent metadata query.
  await page.getByRole('button', { name: 'Pause', exact: true }).click();
  await expect(activity.getByText('Task status paused', { exact: true })).toBeVisible();
  await fixture(page, 'release');
  const interrupted = await fixture(page, 'join');
  expect(interrupted.code).toBe(1);
  expect(interrupted.safe_failure).toBeTruthy();
  expect(interrupted.contexts).toEqual([200,401]);
  expect(interrupted.history).toEqual([[1,2]]);
  await page.getByRole('button', { name: 'Resume', exact: true }).click();
  await expect(activity.getByText('Task status ready', { exact: true })).toBeVisible();
  await fixture(page, 'start', { checkpoint: true });
  const resumed = await fixture(page, 'join');
  expect(resumed.code).toBe(0);
  expect(resumed.history).toEqual([[1,2,3]]);
  expect(resumed.output.run_id).toBe(first.output.run_id);
  await expect(activity.getByText(`Read-only checkpoint ${resumed.output.checkpoint_id}`, { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Pause', exact: true }).click();
  await expect(activity.getByText('Task status paused', { exact: true })).toBeVisible();
  await fixture(page, 'edit');
  await page.getByRole('textbox', { name: 'Append instruction' }).fill('Instruction added after checkpoint');
  await page.getByRole('button', { name: 'Send instruction' }).click();
  const latestCheckpoint = activity.locator('li[data-sequence]').filter({ hasText: `Read-only checkpoint ${resumed.output.checkpoint_id}` });
  await latestCheckpoint.getByRole('button', { name: 'Restart from this checkpoint' }).click();
  await expect(activity.getByText(/Current run .* · pending/)).toBeVisible();
  await fixture(page, 'start', { finish: true });
  const restarted = await fixture(page, 'join');
  expect(restarted.code).toBe(0);
  expect(restarted.output.run_id).not.toBe(first.output.run_id);
  expect(restarted.history).toEqual([[1,2,3]]);
  await expect(activity.getByText('Task status completed', { exact: true })).toBeVisible();
  await expect(activity.getByText(/1 failed/)).toBeVisible();
});
