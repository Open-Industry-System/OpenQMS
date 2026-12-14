import { createHash } from 'node:crypto';
import { constants } from 'node:fs';
import { mkdir, open, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';

const repository = 'Open-Industry-System/OpenQMS';
const sharedOrigins = new Set([
  'https://test-openqms.smartindustry.world',
  'https://test.preview.openqms.smartindustry.world',
]);
const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;
const privateToken = /^[A-Za-z0-9_-]{48}$/;
let stage = '读取私有配置';
let browser;

function requireValue(condition) {
  if (!condition) throw new Error('R6 acceptance check failed');
}

async function readInput(path, local) {
  const file = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const entry = await file.stat();
    requireValue(entry.isFile() && entry.uid === process.getuid() && entry.nlink === 1
      && (entry.mode & 0o777) === 0o600 && entry.size <= 8192);
    const value = JSON.parse(await file.readFile('utf8'));
    const url = new URL(value.origin);
    const credential = local ? value.employee_password : value.browser_grant;
    requireValue(typeof credential === 'string' && privateToken.test(credential)
      && !Object.hasOwn(value, local ? 'browser_grant' : 'employee_password'));
    const isLoopback = url.protocol === 'http:' && url.hostname === '127.0.0.1' && Number(url.port) >= 1024;
    requireValue(value.origin === url.origin && (local ? isLoopback : sharedOrigins.has(url.origin))
      && value.repository === repository && Number.isSafeInteger(value.pr) && value.pr > 0
      && /^[0-9a-f]{40}$/.test(value.head) && /^[0-9a-f]{40}$/.test(value.sha)
      && /^[0-9a-f]{64}$/.test(value.plan) && /^[0-9a-f]{32}$/.test(value.queue_lease)
      && uuid.test(value.report_id) && uuid.test(value.fmea_id)
      && typeof value.verification_result === 'string' && value.verification_result.trim().length > 0
      && value.verification_result.length <= 2000);
    return value;
  } finally {
    await file.close();
  }
}

async function checkRelease(origin, pr, sha, lease, local) {
  const response = await fetch(new URL('/api/health', origin), {
    redirect: 'error', signal: AbortSignal.timeout(10_000),
  });
  requireValue(response.ok && (await response.json()).status === 'ok'
    && response.headers.get('X-OpenQMS-Test-PR') === String(pr)
    && response.headers.get('X-OpenQMS-Test-Version') === sha
    && (local || response.headers.get('X-OpenQMS-R6-Lease') === lease));
}

async function main() {
  const args = process.argv.slice(2);
  const local = args[0] === '--local-exercise';
  if (local) args.shift();
  requireValue(args.length === 2);
  const [inputPath, outputPath] = args;
  const input = await readInput(inputPath, local);
  const { origin, pr, head, sha, plan, queue_lease, report_id, fmea_id } = input;
  const employee = local ? 'r6-staff' : 'demo-engineer';
  const tenant = local ? `r6-${queue_lease}` : null;
  const reportPage = `/capa/${report_id}`;
  const capa = `/api${reportPage}`;
  stage = '确认共享站点版本';
  await checkRelease(origin, pr, sha, queue_lease, local);
  await mkdir(outputPath, { mode: 0o700 });

  stage = '启动验收浏览器';
  browser = await chromium.launch({ headless: local });
  const context = await browser.newContext({ baseURL: origin, locale: 'zh-CN', serviceWorkers: 'block' });
  await context.route('**/*', route => {
    const url = new URL(route.request().url());
    return url.origin === origin || url.protocol === 'data:' ? route.continue() : route.abort();
  });
  if (!local) {
    stage = '授权本轮共享浏览器';
    // Only this request carries the grant. Playwright shares the response cookie with the page.
    const authorization = await context.request.post('/__r6/authorize', {
      headers: { 'X-R6-Browser-Grant': input.browser_grant },
      maxRedirects: 0, timeout: 10_000,
    });
    requireValue(authorization.status() === 204);
    const cookies = await context.cookies(origin);
    requireValue(cookies.some(cookie => cookie.name === '__Host-OpenQMS-R6' && cookie.value
      && cookie.path === '/' && cookie.secure && cookie.httpOnly && cookie.sameSite === 'Strict'));
  }
  stage = local ? '登录本机演练员工' : '登录共享演示质量工程师';
  await context.addInitScript(slug => {
    if (slug) localStorage.setItem('tenant_slug', slug);
    localStorage.setItem('openqms_locale', 'zh-CN');
  }, tenant);
  const page = await context.newPage();
  page.setDefaultTimeout(20_000);
  const response = (method, path, status, timeout = 45_000) => {
    const pending = page.waitForResponse(res => {
      const url = new URL(res.url());
      return url.origin === origin && path.test(url.pathname) && res.request().method() === method;
    }, { timeout }).then(res => {
      requireValue(res.status() === status);
      return res;
    });
    // A selector may fail before its pending response is awaited.
    pending.catch(() => {});
    return pending;
  };
  await page.goto('/login');
  requireValue(new URL(page.url()).origin === origin);
  if (local) {
    await page.locator('#username').fill(employee);
    await page.locator('#password').fill(input.employee_password);
  } else {
    await page.getByRole('button', { name: '使用 质量工程师 账号', exact: true }).click();
    requireValue(await page.locator('#username').inputValue() === employee);
  }
  const signedIn = response('POST', /^\/api\/auth\/login$/, 200);
  await page.locator('button[type="submit"]').click();
  const session = await (await signedIn).json();
  requireValue(session.user.username === employee && session.user.role_key === 'field_qe'
    && session.user.is_active === true && uuid.test(session.user.user_id)
    && typeof session.access_token === 'string' && /^\S+$/.test(session.access_token));
  await page.waitForURL(/\/dashboard(?:\?|$)/);
  const initial = response('GET', new RegExp(`^${capa}$`), 200);
  await page.goto(reportPage);
  const reportResponse = await initial;
  const report = await reportResponse.json();
  stage = '核对租约报告和员工角色';
  const headers = await reportResponse.request().allHeaders();
  requireValue(headers.authorization === `Bearer ${session.access_token}`
    && report.report_id === report_id && report.document_no === '8D-R6-ACCEPTANCE'
    && report.fmea_ref_id === fmea_id && report.status === 'D4_ROOT_CAUSE' && !report.d4_root_cause);
  const read = async path => page.evaluate(async ({ path, authorization, tenant }) => {
    const result = await fetch(path, {
      headers: { Authorization: authorization, ...(tenant && { 'X-Tenant-ID': tenant }) },
      redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(10_000),
    });
    if (!result.ok) throw new Error('R6 business read failed');
    return result.json();
  }, { path, authorization: headers.authorization, tenant });
  const actor = await read('/api/auth/me');
  requireValue(actor.username === employee && actor.role_key === 'field_qe'
    && actor.is_active === true && actor.user_id === session.user.user_id);

  async function completedTask(creation, profile) {
    const task = await creation.json();
    requireValue(uuid.test(task.task_id) && task.target_capa_id === report_id
      && task.model_deployment?.profile === profile);
    const run = await read(`/api/agent/tasks/${task.task_id}/activity?page_size=10`);
    requireValue(run.task_id === task.task_id && run.task_status === 'completed'
      && run.run_status === 'completed' && uuid.test(run.run_id));
    return { task_id: task.task_id, run_id: run.run_id };
  }

  async function continueIfAsked(dialog, finished) {
    const next = dialog.getByRole('button', { name: '按现有资料继续', exact: true });
    await finished.or(next).filter({ visible: true }).first().waitFor({ timeout: 120_000 });
    if (await next.isVisible()) await next.click();
    await finished.waitFor({ timeout: 120_000 });
  }

  const causeText = '定位销磨损，模拟量测孔径偏大';
  const option = (text) => page.locator('.ant-select-dropdown:visible').getByText(text, { exact: true });
  stage = '从 D4 抽屉生成并确认根因';
  if (local) console.error('正在运行 D4 聊天与根因确认。');
  const d4Created = response('POST', /^\/api\/agent\/tasks$/, 201, 600_000);
  const d4Confirmed = response('POST', new RegExp(`^${capa}/d4-candidates/[^/]+/confirm$`), 200, 600_000);
  await page.getByRole('button', { name: 'AI 分析根因', exact: true }).click();
  const d4Dialog = page.getByRole('dialog', { name: 'D4 · AI 分析根因' });
  await d4Dialog.waitFor();
  if (local) {
    if (report.fmea_node_id === 'cause-a') {
      await d4Created;
    } else {
      await d4Dialog.getByRole('combobox', { name: '原因节点', exact: true }).click();
      await option(causeText).click();
    }
    const candidate = d4Dialog.getByRole('button', { name: /^核对并确认 / }).first();
    await continueIfAsked(d4Dialog, candidate);
    await candidate.click();
    const finalRoot = d4Dialog.getByLabel('最终根因', { exact: true });
    requireValue(/定位销|磨损/.test(await finalRoot.inputValue()));
    await d4Dialog.getByRole('button', { name: '是，填入 D4', exact: true }).click();
  } else {
    console.error('D4：选择合成 FMEA 原因。如有提问，核对后按现有资料继续。审阅候选并在抽屉选择「是，填入 D4」。');
  }
  const [d4Creation, confirmation] = await Promise.all([d4Created, d4Confirmed]);
  stage = '核对 D4 任务和确认回执';
  const d4 = await completedTask(d4Creation, 'model_d4_candidate_v1');
  const root = await confirmation.json();
  requireValue(root.state === 'adopted' && uuid.test(root.candidate_id) && uuid.test(root.root_revision_id)
    && new URL(confirmation.url()).pathname === `${capa}/d4-candidates/${root.candidate_id}/confirm`);
  const rootText = confirmation.request().postDataJSON().final_text;
  requireValue(typeof rootText === 'string' && rootText.trim().length > 0);
  await page.reload();
  stage = '刷新核对正式根因';
  const persistedRoot = await read(capa);
  const candidates = (await read(`${capa}/d4-candidates?task_id=${d4.task_id}`)).items;
  requireValue(persistedRoot.d4_root_cause === rootText && candidates.some(candidate =>
    candidate.candidate_id === root.candidate_id && candidate.state === 'adopted'));
  Object.assign(d4, { output_id: root.candidate_id, decision_id: root.root_revision_id });

  stage = '在报告登记独立根因验证';
  if (local) console.error('正在通过报告页登记合成根因验证。');
  await page.locator('[data-e2e="d4-verification-new"]').click();
  await page.locator('[data-e2e="verification-result"] textarea').fill(input.verification_result);
  const verification = response('POST', new RegExp(`^${capa}/root-cause-verifications$`), 200, 600_000);
  if (local) {
    await page.locator('[data-e2e="verification-method"]').getByRole('combobox').click();
    await option('测量').click();
    await page.locator('[data-e2e="d4-cause-select"]').getByRole('combobox').click();
    await option(causeText).click();
    await page.getByRole('checkbox', { name: '我已核对所选 FMEA 失效原因，确认其完整支撑本次根因验证' }).check();
    await page.locator('[data-e2e="verify-pass"]').click();
  } else {
    console.error('验证：核对合成量测结果，选择测量与实际 FMEA 原因，确认来源完整覆盖后提交「通过」。');
  }
  const verified = await verification;
  const verificationBody = verified.request().postDataJSON();
  const verificationResult = await verified.json();
  requireValue(uuid.test(verificationResult.verification_id)
    && verificationResult.source_proof_issued === true && verificationBody.conclusion === 'passed'
    && verificationBody.root_cause_text === rootText && verificationBody.method === 'measurement'
    && verificationBody.source_ref?.fmea_id === fmea_id && verificationBody.source_ref?.cause_node_id === 'cause-a'
    && verificationBody.source_declaration?.declares_complete_coverage === true);
  const advanced = response('POST', new RegExp(`^${capa}/advance$`), 200);
  await page.locator('[data-e2e="capa-advance"]').click();
  requireValue((await (await advanced).json()).capa.status === 'D5_CORRECTION');

  stage = '从 D5 抽屉生成并采纳正式措施';
  if (local) console.error('正在运行 D5 聊天与措施采纳。');
  const d5Created = response('POST', /^\/api\/agent\/tasks$/, 201, 600_000);
  const d5Adopted = response('POST', new RegExp(`^${capa}/d5-proposals/[^/]+/adopt$`), 200, 600_000);
  await page.getByRole('button', { name: 'AI 生成措施', exact: true }).click();
  const d5Dialog = page.getByRole('dialog', { name: 'D5 · AI 生成措施' });
  await d5Dialog.waitFor();
  if (local) {
    const proposal = d5Dialog.getByRole('checkbox', { name: '措施建议 1', exact: true });
    await continueIfAsked(d5Dialog, proposal);
    await proposal.check();
    await d5Dialog.getByRole('button', { name: '是，填入 D5', exact: true }).click();
  } else {
    console.error('D5：如有提问，核对后按现有资料继续。审阅实际建议，勾选一条措施并在抽屉选择「是，填入 D5」。');
  }
  const [d5Creation, adoption] = await Promise.all([d5Created, d5Adopted]);
  const d5 = await completedTask(d5Creation, 'model_d5_proposal_r6_v1');
  const measure = await adoption.json();
  requireValue(measure.state === 'adopted' && uuid.test(measure.proposal_id) && uuid.test(measure.measure_id)
    && new URL(adoption.url()).pathname === `${capa}/d5-proposals/${measure.proposal_id}/adopt`);
  const measureText = adoption.request().postDataJSON().final_text;
  requireValue(typeof measureText === 'string' && measureText.trim().length > 0);
  await page.reload();
  await page.getByLabel(`更正与历史 ${measure.measure_id}`, { exact: true }).waitFor();
  const proposals = (await read(`${capa}/d5-proposals?task_id=${d5.task_id}`)).items;
  const measures = (await read(`${capa}/d5-measures`)).items;
  requireValue(proposals.some(proposal =>
    proposal.proposal_id === measure.proposal_id && proposal.state === 'adopted')
    && measures.some(item => item.measure_id === measure.measure_id && item.proposal_id === measure.proposal_id
      && item.adopted_by === actor.user_id && item.final_text === measureText));
  Object.assign(d5, { output_id: measure.proposal_id, decision_id: measure.measure_id });

  stage = '封存最小验收证据';
  await checkRelease(origin, pr, sha, queue_lease, local);
  const binding = { repository, pr, head, sha, plan, queue_lease };
  const receipt = { ...binding, report_id, actor_id: actor.user_id, completed_at: Math.floor(Date.now() / 1000), d4, d5 };
  const options = { mode: 0o600, flag: 'wx' };
  if (local) {
    await writeFile(join(outputPath, 'r6-chat-local-exercise.json'), JSON.stringify({
      ...receipt, mode: 'local-exercise', verification_id: verificationResult.verification_id,
    }), options);
    console.log('已保存本机 R6 演练结果。');
    return;
  }
  const browserEvidence = JSON.stringify({ ...receipt, verification_id: verificationResult.verification_id,
    source_proof_issued: true, d4_refreshed: true, d5_refreshed: true });
  const browser_sha256 = createHash('sha256').update(browserEvidence).digest('hex');
  await writeFile(join(outputPath, 'browser-evidence.json'), browserEvidence, options);
  await writeFile(join(outputPath, 'r6-chat-evidence.json'), JSON.stringify({ ...receipt, browser_sha256 }), options);
  console.log('已保存 R6 聊天验收证据。');
}

try {
  await main();
} catch (error) {
  const line = error?.stack?.match(/r6-shared-acceptance\.mjs:(\d+):\d+/g)?.slice(0, 2);
  if (line?.length) console.error(line.join(' '));
  console.error(`R6 验收未通过（${stage}）。若业务页面已发生变更，请由受信操作员核对本轮合成报告后再继续。`);
  process.exitCode = 1;
} finally {
  await browser?.close();
}
