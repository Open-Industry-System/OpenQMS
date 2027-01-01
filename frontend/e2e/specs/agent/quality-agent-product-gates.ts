import { expect, test, type BrowserContext, type Locator, type Page } from "../../fixtures/contrast";

type Role = "engineer" | "admin";
type BrowserLogin = { access_token: string; refresh_token: string };
type Source = { receipt_id: string; source_capa_id: string; projection_id: string; projection_digest: string };
type TrialResult = { task_id: string; run_id: string; result_id: string };
type CheckpointResult = TrialResult & { checkpoint_id: string };
type WorkerResult<T> = { code: number; output: T | null; safe_failure: boolean };

const backend = process.env.AGENT_BACKEND_URL!;
const tenant = process.env.AGENT_BROWSER_TENANT!;
const report = process.env.AGENT_BROWSER_REPORT!;
const reportB = process.env.AGENT_BROWSER_REPORT_B!;
const logins: Record<Role, BrowserLogin> = JSON.parse(process.env.AGENT_BROWSER_LOGIN!);
const origins = new Set([new URL(backend).origin, new URL(process.env.AGENT_BROWSER_URL!).origin]);
const firstQuestion = "查 L1120 的来料异常";
const followUp = "按生产当时的图纸核对";
const taskHeaders = { Authorization: `Bearer ${logins.engineer.access_token}`, "X-Tenant-ID": tenant };
const taskApi = `${backend}/api/agent/tasks`;

async function enter(page: Page, context: BrowserContext, role: Role, path: string) {
  // A missing control or response should fail its own step, not stall the serial suite.
  page.setDefaultTimeout(15_000);
  page.setDefaultNavigationTimeout(30_000);
  await context.route("**/*", route => {
    const url = route.request().url();
    return url.startsWith("data:") || origins.has(new URL(url).origin) ? route.continue() : route.abort();
  });
  await context.addInitScript(({ login, slug }) => {
    localStorage.setItem("access_token", login.access_token);
    localStorage.setItem("refresh_token", login.refresh_token);
    localStorage.setItem("tenant_slug", slug);
    localStorage.setItem("openqms_locale", "zh-CN");
  }, { login: logins[role], slug: tenant });
  const [result] = await Promise.all([
    page.waitForResponse(response => new URL(response.url()).pathname === "/api/auth/me"),
    page.goto(path),
  ]);
  expect(result.status()).toBe(200);
  const user = await result.json();
  expect(user.role_key).toBe(role === "engineer" ? "field_qe" : "admin");
  return user;
}

function drawer(page: Page) {
  return page.getByRole("dialog", { name: "Agent 任务" });
}

function activity(page: Page) {
  return drawer(page).getByRole("region", { name: "任务活动" });
}

function sectionButton(sidebar: Locator, label: string) {
  return sidebar.getByRole("tab", { name: label, exact: true })
    .or(sidebar.getByRole("button", { name: label, exact: true }));
}

async function open(page: Page) {
  await page.getByRole("button", { name: "Agent 任务", exact: true }).click();
  await expect(drawer(page)).toBeVisible();
}

async function closeDrawer(page: Page) {
  await drawer(page).getByRole("button", { name: "关闭任务侧栏" }).click();
  await expect(drawer(page)).toHaveCount(0);
}

async function createFromReport(page: Page, initialText = firstQuestion) {
  await expect(page.getByRole("button", { name: "以本报告创建任务", exact: true })).toHaveCount(0);
  await open(page);
  await drawer(page).getByRole("button", { name: "以本报告创建任务", exact: true }).click();
  await drawer(page).getByRole("textbox", { name: "初始指令", exact: true }).fill(initialText);
  const [result] = await Promise.all([
    page.waitForResponse(response =>
      response.request().method() === "POST" && new URL(response.url()).pathname === "/api/agent/tasks"),
    drawer(page).getByRole("button", { name: "创建任务", exact: true }).click(),
  ]);
  expect(result.status()).toBe(201);
  const task = await result.json();
  expect(task.target_capa_id).toBe(report);
  await expect(activity(page).getByText(initialText, { exact: true })).toBeVisible();
  return task.task_id as string;
}

async function append(page: Page, taskId: string, text: string) {
  await drawer(page).getByRole("textbox", { name: "追加指令", exact: true }).fill(text);
  const [response] = await Promise.all([
    page.waitForResponse(result =>
      result.request().method() === "POST" && new URL(result.url()).pathname === `/api/agent/tasks/${taskId}/messages`),
    drawer(page).getByRole("button", { name: "发送指令", exact: true }).click(),
  ]);
  expect(response.status()).toBe(202);
  await expect(activity(page).getByText(text, { exact: true })).toBeVisible();
}

async function fixture<T>(page: Page, action: "run" | "checkpoint" | "edit" | "revoke" | "withdraw" | "restore" | "production"): Promise<T> {
  const response = await page.request.post(`${backend}/__quality_agent_browser/${action}`, {
    headers: { "X-Acceptance-Nonce": process.env.AGENT_HARNESS_NONCE!, "X-Tenant-ID": tenant },
  });
  expect(response.status(), "owned test action reaches the local fixture").toBe(200);
  return await response.json() as T;
}

async function completeRead(page: Page, taskId: string) {
  const worker = await fixture<WorkerResult<TrialResult>>(page, "run");
  expect(worker.code, "fixed D4 worker runs through the owned runtime").toBe(0);
  const output = worker.output!;
  expect(output.task_id).toBe(taskId);
  await expect(activity(page).getByRole("heading", { name: "只读分析结果", exact: true })).toBeVisible();
  return output;
}

async function readTaskResult(page: Page, { task_id, result_id }: TrialResult) {
  const response = await page.request.get(`${taskApi}/${task_id}/results/${result_id}`, { headers: taskHeaders });
  expect(response.status()).toBe(200);
  return await response.json() as { sources: Source[] };
}

test.afterEach(async ({ request }) => {
  const response = await request.get(taskApi, { headers: taskHeaders });
  expect(response.status()).toBe(200);
  const { items } = await response.json() as { items: Array<{ task_id: string; status: string }> };
  for (const { task_id, status } of items) {
    if (status !== "ready" && status !== "paused") continue;
    const snapshot = await request.get(`${taskApi}/${task_id}/activity`, { headers: taskHeaders });
    expect(snapshot.status()).toBe(200);
    const { run_id, lease_epoch } = await snapshot.json();
    const cancelled = await request.post(`${taskApi}/${task_id}/control`, {
      headers: taskHeaders,
      data: { action: "cancel", run_id, expected_epoch: lease_epoch, idempotency_key: crypto.randomUUID() },
    });
    expect(cancelled.status()).toBe(200);
  }
});

test("AG-06 investigates a lot from the workbench and follows the evidence without writes", async ({ page, context }) => {
  await enter(page, context, "engineer", "/dashboard");
  await page.getByRole("button", { name: "AI 助手", exact: true }).click();
  const chat = page.getByRole("dialog", { name: "AI 助手" });
  const box = chat.getByRole("textbox", { name: "输入问题" });
  await box.fill("查一下 L1120 批次泄漏，看看来料、供应商历史和 PFMEA 有没有关联");
  await box.press("Enter");
  const log = chat.getByRole("log");
  await expect(log).toContainText("抽检 32 件，记录不合格 3 件");
  await expect(log.getByRole("link", { name: "查看原单 · IQC-2026-0118" })).toHaveAttribute("href", /^\/iqc\/inspections\//);
  await expect(log).toContainText("尚未确定");
  await log.getByRole("button", { name: "核对实测值和规格限" }).click();
  await expect(log).toContainText("需补充检验项目与实测记录");
  await chat.getByRole("button", { name: /结束调查/ }).click();
  await expect(log).not.toContainText("IQC-2026-0118");
});

test("AG-02 Pi suggests several actions without knowledge search permission or automatic writes", async ({ page, context, request }) => {
  const requests: string[] = [];
  page.on("request", req => {
    const path = new URL(req.url()).pathname;
    if (/\/d[45]-fmea-recommendations$/.test(path) ||
        (req.method() === "POST" && ["/api/agent/assistant", "/api/search/ask", "/api/agent/tasks"].includes(path))) {
      requests.push(path);
    }
  });
  const user = await enter(page, context, "engineer", `/capa/${reportB}`);
  expect(user.permissions.agent_task).toBeGreaterThanOrEqual(2);
  expect(user.permissions.knowledge_graph ?? 0).toBe(0);
  await page.getByRole("button", { name: "AI 助手", exact: true }).click();
  const chat = page.getByRole("dialog", { name: "AI 助手" });
  await expect(chat).toContainText("8D-AGENT-GATE-B");
  await expect(chat.getByRole("button", { name: "分析当前报告的根因" })).toBeEnabled();
  await expect(chat.getByRole("button", { name: "知识问答" })).toHaveCount(0);
  await chat.getByRole("textbox", { name: "输入问题" }).fill("请查看报告历史建议和我的任务进度");
  await expect(chat.getByRole("button", { name: "发送" })).toBeEnabled();
  expect(requests).toEqual([]);
  const [result] = await Promise.all([
    page.waitForResponse(r => new URL(r.url()).pathname === "/api/agent/assistant"),
    chat.getByRole("textbox", { name: "输入问题" }).press("Enter"),
  ]);
  expect(result.status()).toBe(200);
  expect((await result.json()).actions).toEqual(["show_history", "open_tasks"]);
  const suggestions = chat.getByRole("log");
  await expect(suggestions.getByRole("button", { name: "查看报告历史建议" })).toBeVisible();
  await expect(drawer(page)).not.toBeVisible();
  await suggestions.getByRole("button", { name: "打开 Agent 任务" }).click();
  await expect(drawer(page)).toBeVisible();
  expect(requests).toEqual(["/api/agent/assistant"]);
  const denied = await request.post(`${backend}/api/search/ask`, { headers: taskHeaders, data: { question: "内部案例" } });
  expect(denied.status()).toBe(403);
});

test("AG-01 starts a D4 conversation, reopens it and starts a distinct task", async ({ page, context }) => {
  await enter(page, context, "engineer", `/capa/${report}`);
  const original = await createFromReport(page);
  await append(page, original, followUp);
  await expect(activity(page).getByText("排队中", { exact: true })).toHaveCount(2);
  await completeRead(page, original);
  await expect(activity(page).getByText("已确认接收", { exact: true })).toHaveCount(2);
  await closeDrawer(page);
  await open(page);
  await expect(drawer(page).getByRole("combobox", { name: "选择任务" })).toHaveValue(original);
  await expect(activity(page).getByText(followUp, { exact: true })).toBeVisible();
  await closeDrawer(page);
  const second = await createFromReport(page, "独立追查另一项生产条件");
  expect(second).not.toBe(original);
  await expect(activity(page).getByText(followUp, { exact: true })).toHaveCount(0);
});

test("AG-03 FMEA and another report navigation retain the original task target", async ({ page, context }) => {
  await enter(page, context, "engineer", `/capa/${report}`);
  const selected = await createFromReport(page);
  await closeDrawer(page);
  await page.locator('[data-e2e="menu-grp:planning"]').click();
  await page.locator('[data-e2e="menu-fmea"]').click();
  await expect(page).toHaveURL(/\/fmea$/);
  await open(page);
  await expect(drawer(page).getByRole("button", { name: "以本报告创建任务" })).toHaveCount(0);
  await expect(activity(page).getByRole("link", { name: `目标报告 ${report}` })).toBeVisible();
  await closeDrawer(page);
  await page.locator('[data-e2e="menu-capa"]').click();
  await page.locator('[data-e2e="row-8D-AGENT-GATE-B"]').getByRole("button").click();
  await expect(page).toHaveURL(new RegExp(`/capa/${reportB}$`));
  await open(page);
  await expect(drawer(page).getByRole("combobox", { name: "选择任务" })).toHaveValue(selected);
  await drawer(page).getByRole("button", { name: "以本报告创建任务", exact: true }).click();
  await expect(drawer(page)).toContainText(`创建目标报告 ${reportB}`);
  await expect(activity(page).getByRole("link", { name: `目标报告 ${report}` })).toBeVisible();
  await append(page, selected, followUp);
  await expect(activity(page).getByRole("link", { name: `目标报告 ${reportB}` })).toHaveCount(0);
});

test("WB-08 AG-03 create an investigation and reopen its receipts from the workbench", async ({ page, context }) => {
  await enter(page, context, "engineer", "/dashboard");
  await page.getByRole("button", { name: "发起调查" }).click();
  await page.getByRole("button", { name: /8D-OWNED-TRIAL/ }).click();
  await expect(drawer(page)).toContainText(`创建目标报告 ${report}`);
  await drawer(page).getByRole("textbox", { name: "初始指令" }).fill(firstQuestion);
  const [response] = await Promise.all([
    page.waitForResponse(r => r.request().method() === "POST" && new URL(r.url()).pathname === "/api/agent/tasks"),
    drawer(page).getByRole("button", { name: "创建任务", exact: true }).click(),
  ]);
  expect(response.status()).toBe(201);
  const { task_id: id, target_capa_id: target } = await response.json();
  expect(target).toBe(report);
  const result = await readTaskResult(page, await completeRead(page, id));
  expect(result.sources.length).toBeGreaterThan(0);
  await closeDrawer(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.reload();
  const row = page.getByRole("listitem").filter({ has: page.getByTitle(id, { exact: true }) });
  await expect(row.getByRole("link", { name: "8D-OWNED-TRIAL" })).toHaveAttribute("href", "/capa/" + report);
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await row.getByRole("button", { name: "调用证据" }).click();
  await expect(drawer(page).getByRole("combobox", { name: "选择任务" })).toHaveValue(id);
  const calls = drawer(page).getByRole("region", { name: "调用记录" });
  for (const source of result.sources) {
    await expect(calls.getByText("读取凭据 " + source.receipt_id)).toBeVisible();
  }
  await sectionButton(drawer(page), "对话").click();
  await expect(activity(page).getByText(firstQuestion)).toBeVisible();
});

test("AG-05 sidebar capability catalog opens and explains the D4 read capability", { tag: "@target" }, async ({ page, context }) => {
  await enter(page, context, "engineer", `/capa/${report}`);
  await createFromReport(page);
  const capabilities = sectionButton(drawer(page), "模块能力");
  await expect(capabilities, "an actionable capability catalog entry is required").toBeVisible();
  await capabilities.click();
  const entry = drawer(page).getByRole("button", { name: /8D.*D4|D4.*摘要/ });
  await expect(entry).toBeVisible();
  await entry.click();
  await expect(drawer(page).getByText(/capa\.d4\.summary\.masked\.v1/)).toBeVisible();
  await expect(drawer(page).getByText(/读取|只读/, { exact: false }).last()).toBeVisible();
});

test("AG-06 actual D4 read calls expose request scope and source receipts in the call view", { tag: "@target" }, async ({ page, context }) => {
  await enter(page, context, "engineer", `/capa/${report}`);
  const id = await createFromReport(page);
  await append(page, id, followUp);
  const result = await readTaskResult(page, await completeRead(page, id));
  expect(result.sources).toHaveLength(2);
  const calls = sectionButton(drawer(page), "调用记录");
  await expect(calls, "tool calls are separately inspectable").toBeVisible();
  await calls.click();
  const records = drawer(page).getByRole("region", { name: "调用记录", exact: true });
  await expect(records.getByRole("listitem")).toHaveCount(2);
  for (const source of result.sources) {
    const record = records.getByRole("listitem").filter({ hasText: source.receipt_id });
    await expect(record.getByText(`读取凭据 ${source.receipt_id}`, { exact: true })).toBeVisible();
    await expect(record.getByText(`证据投影 ${source.projection_id}`, { exact: true })).toBeVisible();
    await expect(record.getByText(`摘要 ${source.projection_digest}`, { exact: true })).toBeVisible();
    await expect(record.getByText("结果 已交付", { exact: true })).toBeVisible();
    await expect(record.getByRole("link", { name: `请求报告 ${report}` })).toHaveAttribute("href", `/capa/${report}`);
  }
});

test("AG-08 Admin integration pages distinguish connected ERP, failed MES and unconfigured PLM", { tag: "@target" }, async ({ page, context }) => {
  await enter(page, context, "admin", "/dashboard");
  await page.locator('[data-e2e="menu-grp:admin"]').click();
  await page.locator('[data-e2e="menu-grp:integration"]').click();
  for (const [system, caption] of [
    ["erp", "Gate ERP"], ["mes", "Gate MES"], ["plm", ""],
  ] as const) {
    const target = page.locator(`[data-e2e="menu-${system}-connections"]`);
    if (!await target.isVisible()) {
      await page.locator(`[data-e2e="menu-grp:${system}"]`).click();
    }
    const [response] = await Promise.all([
      page.waitForResponse(result => new URL(result.url()).pathname === `/api/${system}/connections`),
      target.click(),
    ]);
    await expect(page).toHaveURL(new RegExp(`/${system}/connections$`));
    expect(response.status()).toBe(200);
    const data = await response.json();
    if (caption) {
      expect(data.items).toEqual([expect.objectContaining({ name: caption })]);
      const row = page.getByRole("row", { name: new RegExp(caption) });
      await expect(row).toBeVisible();
      if (system === "erp") {
        expect(data.items[0].health).toEqual({ status: "healthy", failure_reason: null });
        await expect(row.getByText(/^(连接)?正常$|^已连接$/)).toBeVisible();
      } else {
        expect(data.items[0].health).toEqual({ status: "failed", failure_reason: "timeout" });
        await expect.soft(row.getByText(/连接异常|异常|同步失败/), "MES last sync failure should be visible").toBeVisible();
        await expect.soft(page.getByText("同步超时", { exact: true }), "failure reason should be actionable").toBeVisible();
      }
    } else {
      expect(data.items).toEqual([]);
      await expect.soft(page.getByText("未连接", { exact: true }), "no PLM configuration has an explicit status").toBeVisible();
    }
  }
});

test("AG-16 changing task mode preserves a pending employee draft request", { tag: "@target" }, async ({ page, context }) => {
  await enter(page, context, "engineer", `/capa/${report}`);
  const taskId = await createFromReport(page);
  const drafts = drawer(page).getByRole("region", { name: "草稿申请", exact: true });
  const modes = drafts.getByRole("combobox", { name: "草稿权限模式", exact: true });
  await expect(modes).toHaveValue("manual");
  await expect(modes.locator("option")).toHaveText(["帮我批准", "人工批准", "全部权限"]);

  const result = await completeRead(page, taskId);
  const request = drafts.getByRole("button", { name: "申请保存待验证草稿", exact: true });
  await request.click();
  const old = drafts.getByText("待人工批准 · 提出时的模式 人工批准", { exact: true });
  await expect(old).toBeVisible();

  // AG-13–16: the same sourced result may prepare a private note, but D4 always waits.
  const area = drawer(page).getByRole("region", { name: "调查材料", exact: true });
  const toggle = area.getByRole("button", { name: "调查材料草稿" });
  const apply = area.getByRole("button", { name: "申请保存调查材料" });
  await toggle.click();
  await apply.click();
  await expect(area.getByText("待人工批准 · 人工批准", { exact: true })).toBeVisible();
  await expect(area.getByText("待复核项", { exact: true })).toBeVisible();
  await modes.selectOption("full");
  await expect(modes).toHaveValue("full");
  await expect(old).toBeVisible();
  await expect(drafts.getByRole("button", { name: "批准保存草稿", exact: true })).toBeEnabled();

  await area.getByRole("button", { name: "授权并保存调查材料" }).click();
  await expect(area.getByText("已保存 · 全部权限 · 按任务授权直接保存", { exact: true })).toBeVisible();
  await area.getByRole("button", { name: "拒绝保存材料" }).click();
  await expect(area.getByText("已拒绝 · 人工批准", { exact: true })).toBeVisible();
  await drafts.getByRole("button", { name: "取消申请", exact: true }).click();
  await expect(drafts.getByText("已取消 · 提出时的模式 人工批准", { exact: true })).toBeVisible();
  await request.click();
  const current = drafts.getByText("待人工批准 · 提出时的模式 全部权限", { exact: true });
  await expect(current).toBeVisible();
  await modes.selectOption("manual");
  await expect(modes).toHaveValue("manual");
  await expect(current).toBeVisible();

  await modes.selectOption("auto");
  await expect(modes).toHaveValue("auto");
  await apply.click();
  await expect(area.getByText("待人工批准 · 帮我批准 · 自动审核未完成，转人工", { exact: true })).toBeVisible();
  await area.getByRole("button", { name: "批准保存材料" }).click();
  await expect(area.getByText("已保存 · 帮我批准 · 自动审核未完成，转人工", { exact: true })).toBeVisible();
  await toggle.click();
  await toggle.click();
  const saved = area.getByRole("article").filter({ hasText: "全部权限" });
  await saved.getByText("打开调查材料").click();
  const { sources } = await readTaskResult(page, result);
  for (const source of sources) await expect(saved.getByText(/来源回执/)).toContainText(source.receipt_id);
  await expect(saved.getByRole("button", { name: "共享分析结果" })).toBeVisible();
  await expect(saved.getByRole("button", { name: "批准保存材料" })).toHaveCount(0);
  await expect(current).toBeVisible();
});

test("AG-24 the D4 timeline links actual source receipts and plugin version to its report", async ({ page, context }) => {
  await enter(page, context, "engineer", `/capa/${report}`);
  const taskId = await createFromReport(page);
  const output = await completeRead(page, taskId);
  const { sources } = await readTaskResult(page, output);
  expect(sources).toHaveLength(2);
  const timeline = activity(page);
  await expect(timeline.getByText(`任务 ${taskId}`, { exact: true })).toBeVisible();
  await expect(timeline.getByText(new RegExp(`当前运行 ${output.run_id}`))).toBeVisible();
  await expect(timeline.getByText("插件版本 1.0.0", { exact: true }).first()).toBeVisible();
  const resultRow = timeline.locator("li[data-sequence]").filter({
    has: page.getByRole("heading", { name: "只读分析结果", exact: true }),
  });
  for (const source of sources) {
    expect(source.source_capa_id).toBe(report);
    expect(source.projection_digest).toMatch(/^[0-9a-f]{64}$/);
    const receipt = resultRow.getByText(`读取凭据 ${source.receipt_id}`, { exact: true });
    await expect(receipt).toBeVisible();
    const digest = receipt.locator("..").getByText(`摘要 ${source.projection_digest}`, { exact: true });
    await expect(digest).toBeVisible();
    const geometry = await digest.evaluate(element => ({ client: element.clientWidth, scroll: element.scrollWidth }));
    expect(geometry.client).toBeGreaterThan(0);
    expect(geometry.scroll).toBeLessThanOrEqual(geometry.client);
  }
  await expect(resultRow.locator("time")).toHaveText(/^\d{4}-\d{2}-\d{2}T/);
  await expect(timeline.getByRole("link", { name: `目标报告 ${report}` })).toHaveAttribute("href", `/capa/${report}`);
});

// Run last in the owned browser suite because this scenario permanently revokes its installation.
test("AG-09 follows the verified inspection to order, defects and effective drawing", async ({ page, context }) => {
  await fixture(page, "production");
  await enter(page, context, "engineer", "/dashboard");
  await page.getByRole("button", { name: "AI 助手", exact: true }).click();
  const chat = page.getByRole("dialog", { name: "AI 助手" });
  const box = chat.getByRole("textbox", { name: "输入问题" });
  await box.fill(firstQuestion);
  await box.press("Enter");
  const log = chat.getByRole("log");
  await expect(log).toContainText("12/240 件");
  await log.getByText("查看生产追溯与来源").click();
  for (const value of ["PO-2026-0812", "P1123", "F-03", "LT-07", "Rev.A", "Rev.B"]) {
    await expect(log.getByText(value, { exact: true }).first()).toBeVisible();
  }
  await log.getByRole("button", { name: "核对投入工单、过程不良和当时图纸" }).click();
  await expect(log).toContainText("开工时图纸 DWG-SR42 Rev.A");
  await expect(log).toContainText("本检验单对应的生产追溯");
  await box.fill("帮我起草 SCAR 和 PFMEA 修订草稿");
  await box.press("Enter");
  await expect(log).toContainText("本轮未写入草稿");
  await expect(log).toContainText("跨模块保存须逐项人工确认");
  await log.getByRole("button", { name: "核对关联 8D 的取证范围" }).last().click();
  const launch = log.getByRole("button", { name: "发起独立取证任务" });
  await expect(launch).toBeDisabled();
  for (const kind of ["IQC", "供应商", "PFMEA", "控制计划"]) {
    await log.getByRole("checkbox", { name: new RegExp("^" + kind) }).check();
  }
  const [created] = await Promise.all([
    page.waitForResponse(r => r.url().endsWith("/api/agent/tasks/iqc-evidence") && r.request().method() === "POST"),
    launch.click(),
  ]);
  expect(created.status()).toBe(201);
  const task = await created.json();
  expect(task.target_capa_id).toBe(report);
  const worker = await fixture<WorkerResult<TrialResult>>(page, "run");
  expect(worker.code).toBe(0);
  expect(worker.output?.task_id).toBe(task.task_id);
  const sidebar = drawer(page);
  const material = sidebar.getByRole("region", { name: "调查材料", exact: true });
  await material.getByRole("button", { name: "调查材料草稿" }).click();
  await material.getByRole("button", { name: "申请保存调查材料" }).click();
  const reference = material.getByText(/^IQC IQC-2026-0118 · 批次 L1120 · 抽检 32 · 不良 3 ·/);
  await expect(reference).toBeVisible();
  for (const text of ["供应商 SUP-0028", "PFMEA PFMEA-PV42 v1", "控制计划 CP-PV42 v6"]) {
    await expect(material.getByText(text, { exact: true })).toBeVisible();
  }
  await material.getByRole("button", { name: "批准保存材料" }).click();
  await expect(material.getByText("已保存 · 人工批准", { exact: true })).toBeVisible();
  await material.getByText("打开调查材料", { exact: true }).click();
  await expect(reference).toBeVisible();
  await sidebar.getByRole("button", { name: "PFMEA 控制措施修订" }).click();
  await sidebar.getByLabel("工序", { exact: true }).selectOption("op20");
  await sidebar.getByLabel("失效模式与原因").selectOption("cause-a");
  await sidebar.getByLabel("现行控制").selectOption("pc-a");
  await sidebar.getByLabel("拟改措施").fill("换班复核导向间隙并记录");
  await sidebar.getByLabel("修订原因").fill("核对装配风险");
  await sidebar.getByRole("button", { name: "预览差异与控制计划影响" }).click();
  await expect(sidebar.getByText("反应计划 · 停线隔离，质量复核后恢复")).toBeVisible();
  await sidebar.getByRole("button", { name: "SCAR 草稿", exact: true }).click();
  await sidebar.getByRole("button", { name: "按拒收记录起草" }).click();
  await expect(sidebar.getByLabel("问题描述")).toHaveValue(/L1120.*32 件.*3 件/);
  await sidebar.getByRole("button", { name: "关闭任务侧栏" }).click();
  await expect(chat).toBeVisible();
  await expect(log).toContainText("本轮未写入草稿");
  await log.getByText("查看生产追溯与来源").click();
  await expect(log).toContainText("P1123");
  await chat.getByRole("button", { name: /结束调查/ }).click();
  await expect(log).not.toContainText("P1123");
});

test("AG-11 AG-20 AG-22 pause, checkpoint restart, plugin revocation and source withdrawal", async ({ page, context }) => {
  await enter(page, context, "engineer", `/capa/${report}`);
  const taskId = await createFromReport(page, "仅检查 D4 验证元数据");
  const sidebar = drawer(page);
  const timeline = activity(page);
  const pause = sidebar.getByRole("button", { name: "暂停", exact: true });
  const resume = sidebar.getByRole("button", { name: "继续", exact: true });
  const chooser = sidebar.getByRole("combobox", { name: "选择任务" });
  const analysis = timeline.getByRole("heading", { name: "只读分析结果", exact: true }).last();

  async function checkpoint() {
    const worker = await fixture<WorkerResult<CheckpointResult>>(page, "checkpoint");
    expect(worker.code).toBe(0);
    expect(worker.output?.task_id).toBe(taskId);
    return worker.output!;
  }

  const first = await checkpoint();
  await expect(analysis).toBeVisible();

  await pause.click();
  await expect(timeline.getByText("任务状态 paused", { exact: true })).toBeVisible();
  await append(page, taskId, "暂停期间的元数据输入");
  await resume.click();
  await expect(timeline.getByText("任务状态 ready", { exact: true })).toBeVisible();
  const resumed = await checkpoint();
  expect(resumed.run_id).toBe(first.run_id);
  expect(resumed.checkpoint_id).not.toBe(first.checkpoint_id);
  const checkpointEntry = timeline.locator("li[data-sequence]").filter({ hasText: `只读检查点 ${resumed.checkpoint_id}` });
  await expect(checkpointEntry).toBeVisible();

  await pause.click();
  await expect(timeline.getByText("任务状态 paused", { exact: true })).toBeVisible();
  expect((await fixture<{ changed: boolean }>(page, "edit")).changed).toBe(true);
  await checkpointEntry.getByRole("button", { name: "从此检查点重启" }).click();
  await expect(timeline.getByText(/当前运行 .* · pending/)).toBeVisible();
  expect((await checkpoint()).run_id).not.toBe(first.run_id);
  await expect(timeline.getByText(/1 failed/)).toBeVisible();

  expect((await fixture<{ outcome: string }>(page, "revoke")).outcome).toBe("revoked");
  expect(await fixture<WorkerResult<TrialResult>>(page, "run")).toEqual({
    code: 1, output: null, safe_failure: true,
  });
  await expect(analysis).toBeVisible();
  await pause.click();
  await expect(timeline.getByText("任务状态 paused", { exact: true })).toBeVisible();
  const [deniedResume] = await Promise.all([
    page.waitForResponse(response => new URL(response.url()).pathname === `/api/agent/tasks/${taskId}/control`),
    resume.click(),
  ]);
  expect(deniedResume.status()).toBe(403);
  await expect(chooser).toHaveValue("");
  await expect(timeline).toHaveCount(0);
  await expect(chooser.locator(`option[value="${taskId}"]`)).toBeAttached();
  await chooser.selectOption(taskId);
  await expect(analysis).toBeVisible();

  try {
    await fixture(page, "withdraw");
    const deniedHistory = await page.request.get(`${taskApi}/${taskId}/activity`, { headers: taskHeaders });
    expect([403, 404]).toContain(deniedHistory.status());
    await expect(timeline).toHaveCount(0);
    await expect(page.getByTestId("agent-activity-window")).toHaveCount(0);
    await expect(analysis).toHaveCount(0);
  } finally {
    await fixture(page, "restore");
  }
});
