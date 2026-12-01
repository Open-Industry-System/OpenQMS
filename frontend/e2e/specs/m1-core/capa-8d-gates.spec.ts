import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import { expect, test as base, type Page } from "@playwright/test";
import { getSeedState } from "../../fixtures/seed-state";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";

const lineCode = "DC-DC-100-E2E";
const prefix = "8D-E2E-PV42-";
const reportNumbers = {
  draft: `${prefix}D1`,
  containment: `${prefix}D3`,
  pending: `${prefix}PENDING`,
  closed: `${prefix}CLOSED`,
  outside: `${prefix}OTHER-LINE`,
  documents: "8D-E2E-DOCGATE-001",
  similar: "8D-E2E-LATERAL-BLOCK",
};

type Report = { report_id: string; document_no: string; status: string; product_line_code: string };
type Reports = Record<keyof typeof reportNumbers, Report>;
type Cases = {
  reports: Reports;
  admin: Awaited<ReturnType<typeof seededSession>>;
  factoryId: string;
};

const test = base.extend<{ cases: Cases }>({
  cases: async ({ page }, use) => {
    const seed = await getSeedState();
    const line = seed.product_lines.find(item => item.code === lineCode);
    if (!line) throw new Error(`缺少 8D 验收产品线 ${lineCode}`);
    const admin = await seededSession("admin");
    const { data } = await admin.get<{ items: Report[] }>("/capa", {
      params: { factory_id: line.factory_id, page_size: 1000 },
    });
    const reports = Object.fromEntries(Object.entries(reportNumbers).map(([key, number]) => {
      const item = data.items.find(report => report.document_no === number);
      if (!item) throw new Error(`缺少 8D 验收单 ${number}，请初始化独立浏览器数据库`);
      return [key, item];
    })) as Reports;
    await page.addInitScript(({ factoryId, productLine }) => {
      localStorage.setItem("openqms_locale", "zh-CN");
      localStorage.setItem("current_factory_id", factoryId);
      localStorage.setItem("openqms_product_line", productLine);
    }, { factoryId: line.factory_id, productLine: line.code });
    await use({ reports, admin, factoryId: line.factory_id });
  },
});

function byGate(page: Page, name: string) {
  return page.locator(`[data-e2e="${name}"]`);
}

async function openReport(page: Page, report: Report, status: string) {
  await page.goto(`/capa/${report.report_id}`);
  await expect(byGate(page, "capa-status")).toHaveText(status);
  await expect(page.getByText(report.document_no, { exact: true }).first()).toBeVisible();
}

async function readReportStatus(cases: Cases, report: Report) {
  const { data } = await cases.admin.get<Report>(`/capa/${report.report_id}`, {
    params: { factory_id: cases.factoryId },
  });
  return data.status;
}

async function expectAdvanceBlocked(page: Page, cases: Cases, report: Report, status: string) {
  const advance = byGate(page, "capa-advance");
  if (await advance.isVisible() && await advance.isEnabled()) {
    const [response] = await Promise.all([
      page.waitForResponse(result => result.request().method() === "POST"
        && new URL(result.url()).pathname === `/api/capa/${report.report_id}/advance`),
      advance.click(),
    ]);
    expect([400, 409, 422], await response.text()).toContain(response.status());
  }
  await expect(byGate(page, "capa-status")).toHaveText(status);
  expect(await readReportStatus(cases, report)).toBe(status);
}

function reportPython() {
  const venv = "../backend/.venv/bin/python";
  return process.env.E2E_REPORT_PYTHON ?? (existsSync(venv) ? venv : "python3");
}

test.describe("8D 工程师视角", () => {
  test.use({ storageState: "e2e/.storage-state/engineer.json" });

  test("8D-02 空团队草稿不能推进到问题描述", async ({ page, cases }) => {
    const report = cases.reports.draft;
    await openReport(page, report, "D1_TEAM");
    await expect(page.getByPlaceholder("成员姓名")).toBeVisible();
    await expectAdvanceBlocked(page, cases, report, "D1_TEAM");
  });

  test("8D-05 只有 L1120 遏制草稿时不能推进，页面仍提供执行证据入口", async ({ page, cases }) => {
    const report = cases.reports.containment;
    await openReport(page, report, "D3_INTERIM");
    await expect(byGate(page, "d3-execution-list")).toBeVisible();
    await expect(byGate(page, "d3-execution-add")).toBeVisible();
    await expectAdvanceBlocked(page, cases, report, "D3_INTERIM");
  });

  test("8D-12 8D-15 文档影响未核对时显示审核入口，隐藏审批和直接推进", async ({ page, cases }) => {
    await openReport(page, cases.reports.documents, "D8_GATE_PENDING");
    await expect(byGate(page, "doc-gate-panel")).toBeVisible();
    await expect(byGate(page, "doc-gate-status")).toHaveText(/未分析/);
    await expect(byGate(page, "capa-advance")).toHaveCount(0);
    await expect(byGate(page, "capa-approve")).toHaveCount(0);
  });

  test("8D-15 8D-21 工程师可查看待审批单，审批操作与正式报告下载尚不可用", async ({ page, cases }) => {
    await openReport(page, cases.reports.pending, "D8_APPROVAL_PENDING");
    await expect(byGate(page, "capa-approve")).toHaveCount(0);
    await expect(byGate(page, "capa-reject")).toHaveCount(0);
    await expect(byGate(page, "capa-ppt")).toHaveCount(0);
  });

  test("8D-20 从已结案页面下载正式 PPT，离开网页能核对 D1 到 D8", async ({ page, cases }, info) => {
    const report = cases.reports.closed;
    await openReport(page, report, "D8_CLOSURE");
    const button = byGate(page, "capa-ppt");
    await expect(button).toBeVisible();
    const [download] = await Promise.all([page.waitForEvent("download"), button.click()]);
    expect(download.suggestedFilename()).toMatch(/\.pptx$/i);
    const output = info.outputPath("closed-8d.pptx");
    await download.saveAs(output);
    await info.attach("正式 8D 报告", { path: output });
    const text = execFileSync(reportPython(), ["-c", String.raw`
import re
import sys
from xml.etree.ElementTree import fromstring
from zipfile import ZipFile

with ZipFile(sys.argv[1]) as file:
    for name in file.namelist():
        if re.fullmatch(r"ppt/slides/slide\d+\.xml", name):
            print(" ".join(node.text or "" for node in fromstring(file.read(name)).iter()
                           if node.tag.endswith("}t")))
`, output], { encoding: "utf8" });
    for (let stage = 1; stage <= 8; stage += 1) {
      expect(text).toMatch(new RegExp(`\\bD${stage}\\s`));
    }
    for (const expected of [report.document_no, "L1120", "500", "定位销磨损", "3 个独立制造批", "批准关闭"]) {
      expect(text).toContain(expected);
    }
  });

  test("8D-20 可下载结构化 Excel 证据包并独立复核 L1120", async ({ page, cases }, info) => {
    const report = cases.reports.closed;
    await openReport(page, report, "D8_CLOSURE");
    const name = /(?:Excel|证据包|结构化结果)/i;
    const exportControl = page.getByRole("button", { name }).or(page.getByRole("link", { name })).first();
    await expect(exportControl).toBeVisible();
    const [download] = await Promise.all([page.waitForEvent("download"), exportControl.click()]);
    expect(download.suggestedFilename()).toMatch(/\.xlsx$/i);
    const output = info.outputPath("closed-8d-evidence.xlsx");
    await download.saveAs(output);
    await info.attach("8D Excel 证据包", { path: output });
    execFileSync(reportPython(), [
      "../backend/tests/capa_8d_gates/evidence_workbook_gate.py", output,
      "--report-number", report.document_no, "--lot", "L1120",
    ]);
  });
});

test.describe("8D 审批人视角", () => {
  test.use({ storageState: "e2e/.storage-state/manager.json" });

  test("8D-15 审批人填写理由驳回，回到 D7 且审计保留理由", async ({ page, cases }) => {
    const report = cases.reports.pending;
    const reason = "请复核 PV-42 首件原始记录并补充第三批证据";
    await openReport(page, report, "D8_APPROVAL_PENDING");
    await expect(byGate(page, "capa-approve")).toBeVisible();
    await byGate(page, "capa-reject").click();
    const dialog = page.getByRole("dialog");
    const submit = dialog.getByRole("button", { name: /驳\s*回$/ });
    await expect(submit).toBeDisabled();
    await byGate(page, "capa-reject-reason").fill(reason);
    await submit.click();
    await expect(byGate(page, "capa-status")).toHaveText("D7_PREVENTION");
    expect(await readReportStatus(cases, report)).toBe("D7_PREVENTION");
    const { data } = await cases.admin.get<{
      items: Array<{ record_id: string; changed_fields: { reject_reason?: string } }>;
    }>("/admin/logs/audit", { params: { table_name: "capa_eightd", action: "D8_REJECTED", page_size: 200 } });
    expect(data.items.find(event => event.record_id === report.report_id)?.changed_fields?.reject_reason).toBe(reason);
  });

  test("8D-17 自动建议不可用时，审批人能提交人工相似风险评估并关闭", async ({ page, cases }) => {
    const report = cases.reports.similar;
    await openReport(page, report, "D8_APPROVAL_PENDING");
    const manual = page.getByRole("button", { name: /人工评估|手工评估|人工核对相似/ });
    await expect(manual).toBeVisible();
    await manual.click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByText(/命中依据|匹配依据|相似依据/)).toBeVisible();
    await dialog.getByRole("textbox", { name: /评估结果|评估理由|评估结论/ }).fill(
      "已核查相似产品的适用批次和已上线的预防控制，剩余风险已核清。",
    );
    await dialog.getByRole("button", { name: /保存|确认评估|提交评估/ }).click();
    await expect(dialog).toBeHidden();
    await byGate(page, "capa-approve").click();
    await expect(byGate(page, "capa-status")).toHaveText("D8_CLOSURE");
    expect(await readReportStatus(cases, report)).toBe("D8_CLOSURE");
  });
});

test.describe("8D 只读视角", () => {
  test.use({ storageState: "e2e/.storage-state/viewer.json" });

  test("8D-21 只读用户可从列表打开授权报告，不能创建、编辑或推进", async ({ page, cases }) => {
    const report = cases.reports.closed;
    await page.goto("/capa");
    const row = byGate(page, `row-${report.document_no}`);
    await expect(row).toBeVisible();
    await expect(byGate(page, "capa-create")).toHaveCount(0);
    await row.getByRole("button", { name: /处理|查看/ }).click();
    await expect(page).toHaveURL(new RegExp(`/capa/${report.report_id}$`));
    await expect(byGate(page, "capa-status")).toHaveText("D8_CLOSURE");
    await expect(page.getByRole("button", { name: /关联\s*FMEA/ })).toHaveCount(0);
    await expect(byGate(page, "capa-advance")).toHaveCount(0);
    await expect(byGate(page, "capa-archive")).toHaveCount(0);
  });

  test("8D-21 同厂其他产品线从列表和直接链接均不可见", async ({ page, cases }) => {
    const { closed, outside } = cases.reports;
    expect(outside.product_line_code).not.toBe(lineCode);
    await page.goto("/capa");
    await expect(byGate(page, `row-${closed.document_no}`)).toBeVisible();
    await expect(byGate(page, `row-${outside.document_no}`)).toHaveCount(0);
    const [response] = await Promise.all([
      page.waitForResponse(result => result.request().method() === "GET"
        && new URL(result.url()).pathname === `/api/capa/${outside.report_id}`),
      page.goto(`/capa/${outside.report_id}`),
    ]);
    expect([403, 404]).toContain(response.status());
    await expect(page.getByText(outside.document_no, { exact: true })).toHaveCount(0);
  });
});
