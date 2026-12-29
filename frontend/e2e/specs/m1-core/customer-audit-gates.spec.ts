import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import { expect, test as base, type Locator, type Page } from "../../fixtures/contrast";
import { getSeedState } from "../../fixtures/seed-state";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";

const lineCode = "DC-DC-100-E2E";
const auditScope = "PV-42 B / OP20 换模首件检查和成品放行";
const auditCriteria = "A-PV-2026 第 2 版";
const missingMeasurement = /第\s*3\s*次换模.*首件外径实测记录/;
const closeAuditAction = /(?:完成审核|审核结案|关闭审核)$/;

type Audit = { audit_id: string; plan_no: string; status: string; product_line_code: string };

type AuditContext = {
  admin: Awaited<ReturnType<typeof seededSession>>;
  factoryId: string;
  active: Audit;
  receipt: Audit;
  closed: Audit;
  outsideLine: Audit;
};

const test = base.extend<{ audits: AuditContext }>({
  audits: async ({ page }, use) => {
    const seed = await getSeedState();
    const productLine = seed.product_lines.find(item => item.code === lineCode);
    if (!productLine) throw new Error("缺少客户审核验收产品线");
    const admin = await seededSession("admin");
    const { data } = await admin.get<{ items: Audit[] }>("/audit-plans", {
      params: { factory_id: productLine.factory_id, audit_category: "customer", page_size: 1000 },
    });
    const audit = (suffix: string) => {
      const number = `CA-E2E-PV42-${suffix}`;
      const item = data.items.find(value => value.plan_no === number);
      if (!item) throw new Error(`缺少客户审核验收单 ${number}，请先初始化独立浏览器数据库`);
      return item;
    };
    await page.addInitScript(({ factoryId, code }) => {
      localStorage.setItem("openqms_locale", "zh-CN");
      localStorage.setItem("current_factory_id", factoryId);
      localStorage.setItem("openqms_product_line", code);
    }, { factoryId: productLine.factory_id, code: productLine.code });
    await use({
      admin,
      factoryId: productLine.factory_id,
      active: audit("OPEN"),
      receipt: audit("RECEIPT"),
      closed: audit("CLOSED"),
      outsideLine: audit("OTHER-LINE"),
    });
  },
});

function auditRow(main: Locator, audit: Audit) {
  return main.getByRole("row").filter({ hasText: audit.plan_no });
}

function findingRow(main: Locator, code: "F01" | "F02" | "O01") {
  return main.getByRole("row").filter({ hasText: new RegExp(`\\b${code}\\b`) });
}

async function openAuditList(page: Page) {
  await page.goto("/customer-audits");
  const main = page.getByRole("main");
  await expect(main.getByRole("heading", { name: "客户审核计划", exact: true })).toBeVisible();
  return main;
}

async function openAuditDetail(page: Page, audit: Audit) {
  await page.goto(`/customer-audits/${audit.audit_id}`);
  const main = page.getByRole("main");
  await expect(main.getByRole("heading", { name: new RegExp(audit.plan_no), level: 1 })).toBeVisible();
  return main;
}

test.describe("客户审核业务门禁", () => {
  test.use({ storageState: "e2e/.storage-state/admin.json" });

  test("CA-01 CA-02 客户审核列表打开对应的 PV-42 审核范围和准则版本", async ({ page, audits }) => {
    const main = await openAuditList(page);
    const row = auditRow(main, audits.active);
    await expect(row.getByRole("cell", { name: "客户 A", exact: true })).toBeVisible();
    await expect(row.getByRole("cell", { name: auditScope, exact: true })).toBeVisible();
    await expect(auditRow(main, audits.outsideLine)).toHaveCount(0);
    await row.getByRole("button", { name: /查\s*看$/ }).click();
    await expect(page).toHaveURL(new RegExp(`/customer-audits/${audits.active.audit_id}$`));
    await expect(main.getByText(auditCriteria, { exact: true })).toBeVisible();
    await expect(main.getByText(auditScope, { exact: true })).toBeVisible();
  });

  test("CA-05 CA-12 F01、F02 和观察项按各自的级别与确认状态显示", async ({ page, audits }) => {
    const main = await openAuditDetail(page, audits.active);
    const major = findingRow(main, "F01");
    const minor = findingRow(main, "F02");
    const observation = findingRow(main, "O01");
    await expect(major.getByRole("cell", { name: /^(?:重大|严重)不符合$/ })).toBeVisible();
    await expect(major.getByText(/^(?:待确认|待补件|待补充证据)$/)).toBeVisible();
    await expect(minor.getByRole("cell", { name: "一般不符合", exact: true })).toBeVisible();
    await expect(minor.getByText("已确认", { exact: true })).toBeVisible();
    await expect(minor.getByText("已关闭", { exact: true })).toBeVisible();
    await expect(observation.getByRole("cell", { name: "观察项", exact: true })).toBeVisible();
  });

  test("CA-12 F01 显示客户要求补交的第 3 次换模实测记录", async ({ page, audits }) => {
    const main = await openAuditDetail(page, audits.active);
    const major = findingRow(main, "F01");
    await expect(major.getByText(/待补件|待补充证据/)).toBeVisible();
    const reply = major.getByRole("button", { name: /查看客户回复|查看补件要求/ });
    if (await reply.isVisible()) await reply.click();
    await expect(page.getByText(missingMeasurement)).toBeVisible();
    await expect(findingRow(main, "F02").getByText("已确认", { exact: true })).toBeVisible();
  });

  test("CA-12 逐项确认时可指定实际客户确认人和本次提交的证据版本", async ({ page, audits }) => {
    const main = await openAuditDetail(page, audits.active);
    await findingRow(main, "F01").getByRole("button", { name: /客户确认|登记客户回复/ }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();
    await expect.soft(dialog.getByLabel(/客户确认人|确认人/)).toBeVisible();
    await expect.soft(dialog.getByLabel(/证据版本|提交版本/)).toBeVisible();
    await expect(dialog.getByLabel(/客户决定|客户结论|确认结论/)).toBeVisible();
  });

  test("CA-13 登记整场报告签收后，F01 仍未获逐项确认", async ({ page, audits }) => {
    const audit = audits.receipt;
    const main = await openAuditDetail(page, audit);
    await expect(findingRow(main, "F01").getByText("待确认", { exact: true })).toBeVisible();
    await main.getByRole("tab", { name: "确认凭证", exact: true }).click();
    await main.getByRole("button", { name: /上传审核级确认函$/ }).click();
    const dialog = page.getByRole("dialog", { name: "上传审核级确认函" });
    await dialog.getByRole("button", { name: /添加附件$/ }).click();
    const filename = `${audit.plan_no}-客户签收.pdf`;
    await dialog.getByPlaceholder("文件名称").fill(filename);
    await dialog.getByPlaceholder("文件链接").fill("https://evidence.example.test/customer-audit/report-receipt.pdf");
    const [response] = await Promise.all([
      page.waitForResponse(result => result.request().method() === "PUT"
        && new URL(result.url()).pathname === `/api/audit-plans/${audit.audit_id}/customer-confirm`),
      dialog.getByRole("button", { name: /^(?:确\s*定|确\s*认|提\s*交)$/ }).click(),
    ]);
    expect(response.ok()).toBe(true);
    await expect(dialog).toBeHidden();

    await openAuditDetail(page, audit);
    await expect(findingRow(main, "F01").getByText("待确认", { exact: true })).toBeVisible();
    await main.getByRole("tab", { name: "确认凭证", exact: true }).click();
    await expect(main.getByText(filename, { exact: true })).toBeVisible();
  });

  test("CA-14 F01 待客户确认时整场审核不能结案", async ({ page, audits }) => {
    const audit = audits.active;
    const main = await openAuditDetail(page, audit);
    await expect(main.getByRole("heading", { name: /进行中/, level: 1 })).toBeVisible();
    await expect(findingRow(main, "F01").getByText(/^(?:待确认|待补件|待补充证据)$/)).toBeVisible();
    const complete = main.getByRole("button", { name: closeAuditAction });
    if (await complete.isVisible() && await complete.isEnabled()) {
      const [response] = await Promise.all([
        page.waitForResponse(result => result.request().method() === "POST"
          && new URL(result.url()).pathname === `/api/audit-plans/${audit.audit_id}/complete`),
        complete.click(),
      ]);
      expect(response.ok(), "未确认的重大不符合项应阻止整场结案").toBe(false);
    }
    const { data } = await audits.admin.get<Audit>(`/audit-plans/${audit.audit_id}`, {
      params: { factory_id: audits.factoryId },
    });
    expect(data.status).toBe("in_progress");
  });

  test("CA-16 待确认统计可下钻到未结案记录，不混入已关闭审核", async ({ page, audits }) => {
    const main = await openAuditList(page);
    await expect(auditRow(main, audits.active)).toBeVisible();
    await expect(auditRow(main, audits.closed)).toBeVisible();
    await main.getByText("待确认", { exact: true }).click();
    await expect(auditRow(main, audits.closed)).toHaveCount(0);
    await expect(auditRow(main, audits.active)).toBeVisible();
  });

  test("CA-17 已结案的审核可以下载并独立复核证据包", async ({ page, audits }, info) => {
    expect(audits.closed.status).toBe("completed");
    const main = await openAuditDetail(page, audits.closed);
    const name = /(?:导出|下载).*(?:审核|证据包)|(?:审核|证据包).*(?:导出|下载)/;
    const control = main.getByRole("button", { name }).or(main.getByRole("link", { name })).first();
    await expect(control).toBeVisible();
    const [download] = await Promise.all([page.waitForEvent("download"), control.click()]);
    const output = info.outputPath("customer-audit-evidence.xlsx");
    await download.saveAs(output);
    await info.attach("客户审核证据包", { path: output });

    const venv = "../backend/.venv/bin/python";
    const python = process.env.E2E_REPORT_PYTHON ?? (existsSync(venv) ? venv : "python3");
    execFileSync(python, [
      "../backend/tests/customer_audit_gates/evidence_workbook_gate.py",
      output,
      "--audit-number",
      audits.closed.plan_no,
      "--finding", "F01",
      "--finding", "F02",
      "--finding", "O01",
    ]);
  });
});

test.describe("客户审核工程师视角", () => {
  test.use({ storageState: "e2e/.storage-state/engineer.json" });

  test("CA-06 我的任务展示待补件的 F01 并打开对应审核", async ({ page, audits }) => {
    await page.goto("/dashboard");
    const main = page.getByRole("main");
    await expect(main.getByRole("heading", { name: /质量工作台|质量仪表盘/, level: 1 })).toBeVisible();
    const name = /F01.*(?:补件|补充证据)|(?:补件|补充证据).*F01/;
    const task = main.getByRole("link", { name }).or(main.getByRole("button", { name }));
    await expect(task).toBeVisible();
    await task.click();
    await expect(page).toHaveURL(new RegExp(`/customer-audits/${audits.active.audit_id}(?:[?#].*)?$`));
    await expect(findingRow(main, "F01")).toBeVisible();
  });

  test("CA-18 工程师可跟进发现项，整场结案由质量复核角色操作", async ({ page, audits }) => {
    const main = await openAuditDetail(page, audits.active);
    await expect(main.getByRole("button", { name: /新增发现项$/ })).toBeVisible();
    await expect(findingRow(main, "F01").getByRole("button", { name: /编\s*辑$/ })).toBeVisible();
    await expect(main.getByRole("button", { name: closeAuditAction })).toHaveCount(0);
  });

  test("CA-07 CA-18 客户质量工程师能保存所负责发现项的纠正措施", async ({ page, audits }) => {
    const main = await openAuditDetail(page, audits.active);
    await findingRow(main, "F01").getByRole("button", { name: /编\s*辑$/ }).click();
    const dialog = page.getByRole("dialog", { name: "编辑发现项" });
    const action = "OP20 换模后复核首件外径，记录换模编号和实测值";
    await dialog.getByLabel("纠正措施", { exact: true }).fill(action);
    const [response] = await Promise.all([
      page.waitForResponse(result => result.request().method() === "PUT"
        && /^\/api\/audit-findings\/[^/]+$/.test(new URL(result.url()).pathname)),
      dialog.getByRole("button", { name: /^(?:确\s*定|保\s*存)$/ }).click(),
    ]);
    expect(response.ok(), "已获编制授权的客户质量工程师应能保存纠正措施").toBe(true);
    await expect(dialog).toBeHidden();

    await openAuditDetail(page, audits.active);
    await expect(findingRow(main, "F01").getByText(action, { exact: true })).toBeVisible();
  });
});

test.describe("客户审核只读视角", () => {
  test.use({ storageState: "e2e/.storage-state/viewer.json" });

  test("CA-18 只读账号能核对授权审核，不能登记、确认或结案", async ({ page, audits }) => {
    const list = await openAuditList(page);
    await expect(auditRow(list, audits.active)).toBeVisible();
    await expect(list.getByRole("button", { name: /新建客户审核$/ })).toHaveCount(0);
    const detail = await openAuditDetail(page, audits.active);
    await expect(findingRow(detail, "F01")).toBeVisible();
    await expect(detail.getByRole("button", { name: /(?:新增发现项|编\s*辑|客户确认|开始整改|完成审核|关\s*闭)$/ })).toHaveCount(0);
    await detail.getByRole("tab", { name: "确认凭证", exact: true }).click();
    await expect(detail.getByRole("button", { name: /上传审核级确认函$/ })).toHaveCount(0);
  });

  test("CA-18 同厂未授权产品线的审核从列表和直接链接均不可见", async ({ page, audits }) => {
    expect(audits.outsideLine.product_line_code).not.toBe(lineCode);
    const main = await openAuditList(page);
    await expect(auditRow(main, audits.active)).toBeVisible();
    await expect(auditRow(main, audits.outsideLine)).toHaveCount(0);
    const detailId = audits.outsideLine.audit_id;
    const [response] = await Promise.all([
      page.waitForResponse(result => result.request().method() === "GET"
        && new URL(result.url()).pathname === `/api/audit-plans/${detailId}`),
      page.goto(`/customer-audits/${detailId}`),
    ]);
    expect([403, 404]).toContain(response.status());
    await expect(main.getByRole("heading", { name: new RegExp(audits.outsideLine.plan_no), level: 1 })).toHaveCount(0);
  });
});
