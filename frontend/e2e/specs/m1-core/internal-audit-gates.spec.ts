import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import { expect, test as base, type Locator, type Page } from "../../fixtures/contrast";
import { getSeedState } from "../../fixtures/seed-state";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";

const lineCode = "DC-DC-100-E2E";
const prefix = "IA-E2E-PV42-";
const planNumbers = {
  active: `${prefix}ACTIVE`,
  sampling: `${prefix}SAMPLING`,
  qualified: `${prefix}QUALIFIED`,
  unqualified: `${prefix}UNQUALIFIED`,
  closeBlocked: `${prefix}CLOSE-BLOCK`,
  closed: `${prefix}CLOSED`,
  otherLine: `${prefix}OTHER-LINE`,
};

type Plan = {
  audit_id: string;
  plan_no: string;
  status: string;
  actual_date: string | null;
  audit_scope: string;
  audit_criteria: string;
  product_line_code: string;
};
type Plans = Record<keyof typeof planNumbers, Plan>;
type AuditCase = {
  plans: Plans;
  admin: Awaited<ReturnType<typeof seededSession>>;
  factoryId: string;
};

const test = base.extend<{ auditCase: AuditCase }>({
  auditCase: async ({ page }, use) => {
    const seed = await getSeedState();
    const line = seed.product_lines.find(item => item.code === lineCode);
    if (!line) throw new Error(`缺少内审验收产品线 ${lineCode}`);

    const admin = await seededSession("admin");
    const { data } = await admin.get<{ items: Plan[] }>("/audit-plans", {
      params: { factory_id: line.factory_id, audit_category: "internal", page_size: 1000 },
    });
    const plans = Object.fromEntries(Object.entries(planNumbers).map(([role, number]) => {
      const item = data.items.find(plan => plan.plan_no === number);
      if (!item) throw new Error(`缺少内审验收单 ${number}，请初始化浏览器测试库`);
      return [role, item];
    })) as Plans;

    await page.addInitScript(({ factoryId, code }) => {
      localStorage.setItem("openqms_locale", "zh-CN");
      localStorage.setItem("current_factory_id", factoryId);
      localStorage.setItem("openqms_product_line", code);
    }, { factoryId: line.factory_id, code: line.code });
    await use({ plans, admin, factoryId: line.factory_id });
  },
});

function planIdentifier(plan: Plan) {
  return new RegExp(`${plan.audit_id.slice(0, 8)}|${plan.plan_no}`, "i");
}

function planRow(main: Locator, plan: Plan) {
  return main.getByRole("row").filter({ hasText: planIdentifier(plan) });
}

function findingRow(panel: Locator, code: "IA-F01" | "IA-F02" | "IA-O01") {
  return panel.getByRole("row").filter({ hasText: code });
}

async function openList(page: Page) {
  await page.goto("/internal-audits");
  const main = page.getByRole("main");
  await expect(main.getByRole("heading", { name: "内部审核管理", exact: true })).toBeVisible();
  return main;
}

async function openPlan(page: Page, plan: Plan) {
  await page.goto(`/internal-audits/${plan.audit_id}`);
  const main = page.getByRole("main");
  await expect(main.getByRole("heading", { name: planIdentifier(plan) })).toBeVisible();
  return main;
}

async function openPanel(main: Locator, tab: "发现项" | "审核报告") {
  await main.getByRole("tab", { name: tab, exact: true }).click();
  return main.getByRole("tabpanel");
}

async function readPlan(auditCase: AuditCase, plan: Plan) {
  const { data } = await auditCase.admin.get<Plan>(`/audit-plans/${plan.audit_id}`, {
    params: { factory_id: auditCase.factoryId },
  });
  return data;
}

async function submitPlanAction(page: Page, plan: Plan, action: Locator, operations: string[]) {
  const [response] = await Promise.all([
    page.waitForResponse(result => {
      const route = new URL(result.url()).pathname;
      return result.request().method() === "POST"
        && operations.some(operation => route === `/api/audit-plans/${plan.audit_id}/${operation}`);
    }, { timeout: 8000 }),
    (async () => {
      await action.click();
      const dialog = page.getByRole("dialog").or(page.locator(".ant-popover:not(.ant-popover-hidden)")).last();
      if (await dialog.isVisible()) {
        await dialog.getByRole("button", { name: /^(确认|确\s*定|审核结案|开始审核)$/ }).click();
      }
    })(),
  ]);
  return response;
}

test.describe("内审只读视角", () => {
  test.use({ storageState: "e2e/.storage-state/viewer.json" });

  test("IA-03 IA-08 从审核计划查看白班证据、待补审夜班和原审核准则", async ({ page, auditCase }) => {
    const plan = auditCase.plans.active;
    const main = await openList(page);
    const row = planRow(main, plan);
    await expect(row).toContainText(plan.audit_scope);
    await row.getByRole("button", { name: /查看详情$/ }).click();
    await expect(page).toHaveURL(new RegExp(`/internal-audits/${plan.audit_id}$`));
    await expect(main.getByText(plan.audit_criteria, { exact: true })).toBeVisible();

    const day = main.getByRole("row").filter({ hasText: "OP20 白班首件和交接班抽查" });
    const night = main.getByRole("row").filter({ hasText: "OP20 夜班换模首件补审" });
    const result = day.locator(".ant-select-selection-item");
    await result.hover();
    await day.evaluate(row => Promise.allSettled(row.getAnimations({ subtree: true })
      .filter(animation => animation instanceof CSSTransition)
      .map(animation => animation.finished)).then(() => undefined));
    expect(await result.evaluate(el => window.checkTextContrast(el, 4.5))).toEqual([]);
    await expect(day.getByPlaceholder("输入证据")).toHaveValue("DAY-OP20-01");
    await expect(day.getByPlaceholder("输入证据")).toBeDisabled();
    await expect(night.getByPlaceholder("输入证据")).toHaveValue("");
    await expect(night.getByPlaceholder("输入证据")).toBeDisabled();
  });

  test("IA-10 IA-20 发现项显示不同级别与状态，只读人不能变更审核", async ({ page, auditCase }) => {
    const main = await openPlan(page, auditCase.plans.active);
    await expect(main.getByRole("button", { name: /(?:编辑|添加检查项|完成|审核结案)$/ })).toHaveCount(0);
    const panel = await openPanel(main, "发现项");
    await expect(findingRow(panel, "IA-F01").getByRole("cell", { name: /^(重大|严重)不符合$/ })).toBeVisible();
    await expect(findingRow(panel, "IA-F01").getByText(/^(处理中|整改中)$/)).toBeVisible();
    await expect(findingRow(panel, "IA-F02").getByRole("cell", { name: "一般不符合", exact: true })).toBeVisible();
    await expect(findingRow(panel, "IA-F02").getByText("已关闭", { exact: true })).toBeVisible();
    await expect(findingRow(panel, "IA-O01").getByRole("cell", { name: "观察项", exact: true })).toBeVisible();
    await expect(panel.getByRole("button", { name: /(?:添加发现项|创建\s*CAPA|关\s*闭)$/ })).toHaveCount(0);
  });

  test("IA-20 同厂其他产品线的审核不可从列表或直接详情读取", async ({ page, auditCase }) => {
    const main = await openList(page);
    const foreign = auditCase.plans.otherLine;
    expect(foreign.product_line_code).not.toBe(lineCode);
    await expect(planRow(main, auditCase.plans.active)).toBeVisible();
    await expect(planRow(main, foreign)).toHaveCount(0);

    const [response] = await Promise.all([
      page.waitForResponse(result => result.request().method() === "GET"
        && new URL(result.url()).pathname === `/api/audit-plans/${foreign.audit_id}`),
      page.goto(`/internal-audits/${foreign.audit_id}`),
    ]);
    expect([403, 404]).toContain(response.status());
    await expect(main.getByText(foreign.audit_scope, { exact: true })).toHaveCount(0);
  });
});

test.describe("内审审核员视角", () => {
  test.use({ storageState: "e2e/.storage-state/engineer.json" });

  test("IA-03 IA-09 检查表能把未覆盖班次明确记录为待补审", async ({ page, auditCase }) => {
    const plan = auditCase.plans.sampling;
    const main = await openPlan(page, plan);
    const night = main.getByRole("row").filter({ hasText: "OP20 夜班换模首件补审" });
    await night.getByRole("combobox").click();
    const status = /^(未覆盖|待补审|尚未审核)$/;
    const uncovered = page.locator(".ant-select-dropdown:visible").getByText(status);
    await expect(uncovered).toBeVisible();
    await uncovered.click();
    const dialog = page.getByRole("dialog", { name: "说明审核范围限制" });
    await dialog.getByLabel("原因").fill("设备停机，待夜班恢复后补审");
    const deadline = dialog.getByLabel("补审期限");
    await deadline.fill("2026-12-05");
    await deadline.press("Tab");
    const [save] = await Promise.all([
      page.waitForResponse(response => response.request().method() === "PUT"
        && new URL(response.url()).pathname === `/api/audit-plans/${plan.audit_id}`),
      dialog.getByRole("button", { name: /^确\s*定$/ }).click(),
    ]);
    expect(save.ok(), await save.text()).toBe(true);
    await expect(night.getByText(status)).toBeVisible();

    await page.reload();
    await expect(night.getByText(status)).toBeVisible();
    await expect(night.getByPlaceholder("输入证据")).toHaveValue("");
  });

  test("IA-12 合格审核组长签发报告时保留未关闭的整改事项", async ({ page, auditCase }) => {
    const plan = auditCase.plans.active;
    let main = await openPlan(page, plan);
    let report = await openPanel(main, "审核报告");
    await expect(report.getByText(/IA-F01/)).toBeVisible();
    await expect(report.getByText(/状态.*(处理中|整改中)/).first()).toBeVisible();

    const publish = report.getByRole("button", { name: /签发|发布/ });
    await expect(publish).toBeEnabled();
    await publish.click();
    const dialog = page.getByRole("dialog");
    if (await dialog.isVisible()) {
      await dialog.getByRole("button", { name: /确认|确\s*定|签发|发布/ }).click();
    }
    await expect(report.getByText(/已签发|已发布/).first()).toBeVisible();
    main = await openPlan(page, plan);
    report = await openPanel(main, "审核报告");
    await expect(report.getByText(/已签发|已发布/).first()).toBeVisible();
    const findings = await openPanel(main, "发现项");
    await expect(findingRow(findings, "IA-F01").getByText(/^(处理中|整改中)$/)).toBeVisible();
    expect(["completed", "closed"]).not.toContain((await readPlan(auditCase, plan)).status);
  });
});

test.describe("内审质量负责人视角", () => {
  test.use({ storageState: "e2e/.storage-state/manager.json" });

  test("IA-06 具备过程审核资格的计划可以开审并记下实际日期", async ({ page, auditCase }) => {
    const plan = auditCase.plans.qualified;
    const main = await openPlan(page, plan);
    const heading = main.getByRole("heading", { name: planIdentifier(plan) });
    await expect(heading).toContainText("待执行");
    const response = await submitPlanAction(page, plan, main.getByRole("button", { name: /开始(?:审核)?$/ }), ["start"]);
    expect(response.ok()).toBe(true);
    await expect(heading).toContainText("进行中");
    const persisted = await readPlan(auditCase, plan);
    expect(persisted.status).toBe("in_progress");
    expect(persisted.actual_date).toMatch(/^\d{4}-\d{2}-\d{2}$/);
  });

  test("IA-06 组长资格与审核类型不符时，计划保持待执行", async ({ page, auditCase }) => {
    const plan = auditCase.plans.unqualified;
    const main = await openPlan(page, plan);
    const heading = main.getByRole("heading", { name: planIdentifier(plan) });
    await expect(heading).toContainText("待执行");
    const start = main.getByRole("button", { name: /开始(?:审核)?$/ });
    if (await start.isVisible() && await start.isEnabled()) {
      const response = await submitPlanAction(page, plan, start, ["start"]);
      expect([400, 403, 409, 422], await response.text()).toContain(response.status());
    }
    await expect(heading).toContainText("待执行");
    expect((await readPlan(auditCase, plan)).status).toBe("planned");
  });

  test("IA-15 重大项未验证且夜班未审时，质量负责人无法结案", async ({ page, auditCase }) => {
    const plan = auditCase.plans.closeBlocked;
    const main = await openPlan(page, plan);
    const night = main.getByRole("row").filter({ hasText: "OP20 夜班换模首件补审" });
    await expect(night.getByPlaceholder("输入证据")).toHaveValue("");
    const findings = await openPanel(main, "发现项");
    const major = findingRow(findings, "IA-F01");
    await expect(major.getByText(/^(开放|处理中|整改中)$/)).toBeVisible();

    const close = main.getByRole("button", { name: /(?:^|\s)(?:完成(?:审核)?|(?:正式|审核)?结案|关闭审核)$/ });
    if (await close.isVisible() && await close.isEnabled()) {
      const response = await submitPlanAction(page, plan, close, ["complete", "close", "closeout"]);
      expect([400, 403, 409, 422], await response.text()).toContain(response.status());
    }
    expect(["completed", "closed"]).not.toContain((await readPlan(auditCase, plan)).status);
  });

  test("IA-17 从未关闭重大项统计进入明细，已结案审核不混入", async ({ page, auditCase }) => {
    const main = await openList(page);
    const open = planRow(main, auditCase.plans.active);
    const closed = planRow(main, auditCase.plans.closed);
    await expect(open).toBeVisible();
    await expect(closed).toBeVisible();
    const filter = /未关闭.*(?:严重|重大)不符合|(?:严重|重大)不符合.*未关闭|严重不符合项/;
    const metric = main.getByRole("button", { name: filter }).or(main.getByRole("link", { name: filter }));
    await expect(metric).toBeVisible();
    await metric.click();
    await expect(open).toBeVisible();
    await expect(closed).toHaveCount(0);
  });

  test("IA-19 下载已结案 Excel，并在系统之外核对发现项和签核", async ({ page, auditCase }, info) => {
    const plan = auditCase.plans.closed;
    const main = await openPlan(page, plan);
    await expect(main.getByRole("heading", { name: planIdentifier(plan) })).toContainText(/已完成|已结案/);
    const report = await openPanel(main, "审核报告");
    const label = /(?:导出|下载).*(?:Excel|证据包)|(?:Excel|证据包).*(?:导出|下载)/i;
    const exportButton = report.getByRole("button", { name: label }).or(report.getByRole("link", { name: label }));
    await expect(exportButton).toBeVisible();
    const [download] = await Promise.all([page.waitForEvent("download"), exportButton.click()]);
    expect(download.suggestedFilename()).toMatch(/\.xlsx$/i);
    const workbook = info.outputPath("internal-audit-evidence.xlsx");
    await download.saveAs(workbook);
    await info.attach("内审证据包", { path: workbook });

    const venv = "../backend/.venv/bin/python";
    const python = process.env.E2E_REPORT_PYTHON ?? (existsSync(venv) ? venv : "python3");
    execFileSync(python, [
      "../backend/tests/internal_audit_gates/evidence_workbook_gate.py", workbook,
      "--audit-number", plan.plan_no, "--finding", "IA-F01", "--finding", "IA-F02", "--finding", "IA-O01",
    ]);
  });
});
