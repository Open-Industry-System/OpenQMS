import { expect as baseExpect, test } from '@playwright/test';

const expect = baseExpect.configure({ timeout: 15000 });
const tenant = process.env.AGENT_BROWSER_TENANT!;
const report = process.env.AGENT_BROWSER_REPORT!;
const backend = process.env.AGENT_BACKEND_URL!;
const input = JSON.parse(process.env.AGENT_BROWSER_LOGIN!);
const origins = new Set([new URL(backend).origin, new URL(process.env.AGENT_BROWSER_URL!).origin]);

test('已采纳措施触发两类评估，分别决策、正式开启修订、撤权清空依据', async ({ browser, request }) => {
  test.setTimeout(320000);
  const advance = async (action: string) => {
    const response = await request.post(`${backend}/__r7_browser/${action}`, {
      headers: { 'X-Acceptance-Nonce': input.nonce, 'X-Tenant-ID': tenant },
    });
    expect(response.status(), `Fixture ${action}: ${await response.text()}`).toBe(200);
  };
  const context = await browser.newContext({ viewport: { width: 1500, height: 940 } });
  await context.route('**/*', route => {
    const url = route.request().url();
    return url.startsWith('data:') || origins.has(new URL(url).origin) ? route.continue() : route.abort();
  });
  await context.addInitScript(slug => {
    localStorage.setItem('tenant_slug', slug);
    localStorage.setItem('openqms_locale', 'zh-CN');
  }, tenant);
  const page = await context.newPage();
  const unexpected: string[] = [];
  page.on('request', req => {
    if (req.url().includes('/pfmea-impact/tasks') && req.method() === 'POST') unexpected.push(req.method());
  });
  await page.goto('/login');
  await page.locator('#username').fill('trial-executor');
  await page.locator('#password').fill(input.password);
  await page.locator('button[type=submit]').click();
  await expect(page).toHaveURL(/dashboard/);
  await page.goto(`/capa/${report}`);
  const card = page.locator('[data-e2e=fmea-impact]');
  const design = card.locator('[data-kind=DFMEA]');
  const processRow = card.locator('[data-kind=PFMEA]');
  const drawer = page.getByRole('dialog');
  const save = drawer.getByRole('button', { name: '保存决定' });
  const prompt = page.getByText('FMEA 影响评估已完成，请查看报告中的建议。');
  await expect(card).toContainText('D5', { timeout: 15000 });
  await expect(card.getByText(/图纸 B → 已批准 PPAP PPAP-BRK-12/)).toHaveCount(2);
  for (const [index, number] of ['DFMEA-BRK-012', 'PFMEA-BRK-004'].entries()) {
    const candidate = card.getByRole('article', { name: `适用文件 ${number}` });
    await candidate.getByRole('button', { name: '确认关联' }).click();
    await expect(card).toContainText(`适用文件 · 已确认 ${index + 1} / 2`);
  }
  await advance('adopt');
  await expect(prompt).toBeVisible({ timeout: 120000 });
  await expect(card).toContainText('2 份待决策', { timeout: 120000 });
  await expect(design).toContainText('DFMEA-BRK-012 · v1.0');
  await expect(processRow).toContainText('PFMEA-BRK-004 · v1.0');
  await page.reload();
  await expect(card).toContainText('2 份待决策', { timeout: 20000 });
  await advance('rescan');
  await expect(prompt).toHaveCount(0);
  await page.getByRole('button', { name: 'FMEA · 2 份待决策' }).click();
  await processRow.getByRole('button', { name: '判断是否更新' }).click();
  await expect(drawer).toContainText('工单与扭矩程序匹配校验');
  await drawer.getByRole('radio', { name: '待核实' }).check();
  await expect(save).toBeDisabled();
  await drawer.locator('textarea').fill('请核对 OP40 换型首件的程序联锁记录。');
  await save.click();
  await expect(processRow).toContainText('待核实');
  await expect(card).toContainText('1 份待决策');
  await drawer.locator('.ant-drawer-close').click();
  await design.getByRole('button', { name: '判断是否更新' }).click();
  await expect(drawer).toContainText('静载刚度校核');
  await expect(drawer).toContainText('振动耐久后的残余扭矩验证');
  await drawer.getByRole('radio', { name: '需要更新' }).check();
  await save.click();
  await expect(design).toContainText('待更新');
  await expect(processRow).toContainText('待核实');
  await advance('check');
  await drawer.getByRole('button', { name: '前往 FMEA 修订' }).click();
  await expect(page).toHaveURL(new RegExp(`/fmea/${input.design}$`));
  await expect(page.getByText(/8D 修订建议 · 8D-2026-0268 · 基于 v1.0/)).toBeVisible();
  await page.getByText(/查看已验证根因、措施及建议/).click();
  await expect(page.getByText(/建议调整 · 增加振动耐久后的残余扭矩验证/)).toBeVisible();
  await expect(page.getByText(/建议调整 · 增加工单与扭矩程序匹配校验/)).toHaveCount(0);
  await page.getByRole('button', { name: '开启修订' }).click();
  await page.getByLabel('填写退回或修订原因').fill('依据 8D-2026-0268 补充振动耐久后的残余扭矩验证。');
  await page.getByRole('button', { name: '创建草稿' }).click();
  await expect(page.getByText('修订草稿', { exact: true }).first()).toBeVisible();
  await page.goBack();
  await expect(design).toContainText('修订草稿');
  await processRow.getByRole('button', { name: '继续核实' }).click();
  await expect(drawer).toContainText('换型首件的程序联锁记录');
  await advance('revoke-source');
  await expect(drawer).toHaveCount(0, { timeout: 10000 });
  await expect(card.locator('article')).toHaveCount(0);
  await expect(page.getByText(/换型首件的程序联锁记录|DFMEA-BRK-012|PFMEA-BRK-004/)).toHaveCount(0);
  expect(unexpected).toEqual([]);
  await context.close();
});
