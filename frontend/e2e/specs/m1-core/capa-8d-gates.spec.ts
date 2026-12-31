import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import { expect, test as base, type Locator, type Page } from "../../fixtures/contrast";
import { getSeedState } from "../../fixtures/seed-state";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";
import type { CorrectiveActionRecord, EffectivenessVerificationRecord } from "../../../src/api/capaStageEvidence";

const lineCode = "DC-DC-100-E2E";
const prefix = "8D-E2E-PV42-";
const reportNumbers = {
  draft: `${prefix}D1`,
  containment: `${prefix}D3`,
  analysis: `${prefix}D4`,
  verified: `${prefix}D4-VERIFIED`,
  corrective: `${prefix}D5`,
  effectiveness: `${prefix}D6`,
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
      // 前一个用例可能等待多轮页面轮询，读取验收单时不要复用已空闲的连接。
      httpAgent: false,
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

async function postFromPage<T>(page: Page, report: Report, action: string, button: Locator): Promise<T> {
  const [response] = await Promise.all([
    page.waitForResponse(result => result.request().method() === "POST"
      && new URL(result.url()).pathname === `/api/capa/${report.report_id}/${action}`),
    button.click(),
  ]);
  expect(response.ok(), `HTTP ${response.status()} ${await response.text()}`).toBe(true);
  return response.json();
}

async function expectAdvanceTo(page: Page, cases: Cases, report: Report, status: string) {
  const result = await postFromPage<{ capa: Report }>(page, report, "advance", byGate(page, "capa-advance"));
  expect(result.capa.status).toBe(status);
  await expect(byGate(page, "capa-status")).toHaveText(status);
  expect(await readReportStatus(cases, report)).toBe(status);
}

function reportPython() {
  const venv = "../backend/.venv/bin/python";
  return process.env.E2E_REPORT_PYTHON ?? (existsSync(venv) ? venv : "python3");
}

test.describe("8D 工程师视角", () => {
  test.use({ storageState: "e2e/.storage-state/engineer.json" });

  test("全站 AI 助手跟随当前页面，打开窗口不提交报告或启动任务", async ({ page, cases }) => {
    const submissions: string[] = [];
    page.on("request", request => {
      const pathname = new URL(request.url()).pathname;
      if (/\/d[45]-fmea-recommendations$/.test(pathname) ||
          (request.method() === "POST" && ["/api/agent/tasks", "/api/agent/assistant", "/api/search/ask"].includes(pathname))) {
        submissions.push(pathname);
      }
    });
    const launcher = page.locator("header").getByRole("button", { name: "AI 助手", exact: true });
    const chat = page.getByRole("dialog", { name: "AI 助手", exact: true });
    await page.goto("/dashboard");
    await launcher.click();
    await expect(chat).toBeInViewport({ ratio: 1 });
    await expect(chat.getByRole("textbox")).toBeEnabled();
    await page.keyboard.press("Escape");
    await expect(chat).toBeHidden();
    await openReport(page, cases.reports.corrective, "D5_CORRECTION");
    await launcher.click();
    await expect(chat).toBeInViewport({ ratio: 1 });
    await expect(chat).toContainText(cases.reports.corrective.document_no);
    await expect(chat).toContainText("D5 永久纠正措施");
    await expect(chat.getByRole("tab")).toHaveCount(0);
    await expect(chat.getByRole("textbox")).toBeEnabled();
    expect(submissions).toEqual([]);
  });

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

  test("8D-04 导入后四类快照的标题、记录数和操作入口清晰可读", async ({ page, cases }) => {
    const report = cases.reports.containment;
    await openReport(page, report, "D3_INTERIM");
    const button = byGate(page, "d3-import-button");
    await postFromPage(page, report, "d3/import", button);
    const titles = { inventory: "库存", shipment: "发货", iqc: "来料检验", spc: "统计过程控制" };
    for (const [type, title] of Object.entries(titles)) {
      const card = byGate(page, `d3-snapshot-card-${type}`);
      await expect(card.getByText(title, { exact: true })).toBeVisible();
      await expect(card.getByText(/记录数\s*[:：]\s*\d+/).first()).toBeVisible();
      await expect.poll(() => card.evaluate(el => window.checkTextContrast(el, 4.5))).toEqual([]);
    }
    await expect(button).toBeEnabled();
    const menu = page.locator(".qf-menu .ant-menu-item-selected");
    await expect(menu).toBeVisible();
    for (const item of [button, menu]) {
      await expect.poll(() => item.evaluate(el => window.checkTextContrast(el, 4.5))).toEqual([]);
    }
  });

  for (const state of ["analysis", "verified"] as const) {
    test(`8D-07 右侧助手打开时现场验证静默刷新，关闭预览时无探测或报错（${state === "analysis" ? "空记录" : "已有记录"}）`, async ({ page, cases }) => {
      const report = cases.reports[state];
      const errors: string[] = [];
      page.on("pageerror", error => errors.push(error.name));
      page.on("console", message => {
        if (message.type() === "error") {
          const { url, lineNumber } = message.location();
          errors.push(`console.error ${url.startsWith("http") ? new URL(url).pathname : "page"}:${lineNumber}`);
        }
      });
      page.on("response", response => {
        if (response.status() >= 400) errors.push(`HTTP ${response.status()} ${new URL(response.url()).pathname}`);
      });
      page.on("request", request => {
        const path = new URL(request.url()).pathname;
        if (path === "/api/agent/tasks/availability" || path.includes("/d4-text-preview/") || /\/d[45]-fmea-recommendations$/.test(path)
            || (path.startsWith("/api/") && ["POST", "PUT", "PATCH", "DELETE"].includes(request.method()))) {
          errors.push(`${request.method()} ${path}`);
        }
      });
      const [capabilities] = await Promise.all([
        page.waitForResponse(response => new URL(response.url()).pathname === "/api/capa/capabilities"),
        openReport(page, report, "D4_ROOT_CAUSE"),
      ]);
      expect(capabilities.status()).toBe(200);
      expect((await capabilities.json()).d4_text_preview_enabled).toBe(false);
      await page.getByRole("button", { name: "AI 助手", exact: true }).click();
      const chat = page.getByRole("dialog", { name: "AI 助手", exact: true });
      await expect(chat).toContainText(report.document_no);
      await expect(chat).toContainText("D4 根因分析");
      const card = byGate(page, "d4-verification-card");
      const content = state === "analysis" ? card.getByText("新增验证，记录现场如何核实根因。") : byGate(page, "verification-item-0");
      await expect(content).toBeVisible();
      await page.evaluate(() => document.fonts.ready.then(() => undefined));

      // Observe the whole interval. A spinner can appear and disappear between two assertions.
      const observation = await content.evaluateHandle(node => {
        const card = node.closest('[data-e2e="d4-verification-card"]')!;
        const height = card.getBoundingClientRect().height;
        let resized = false;
        let loading = false;
        const resize = new ResizeObserver(() => {
          if (Math.abs(card.getBoundingClientRect().height - height) > 1) resized = true;
        });
        const changes = new MutationObserver(() => {
          if (card.querySelector(".ant-spin")) loading = true;
        });
        resize.observe(card);
        changes.observe(card, { childList: true, subtree: true });
        return () => {
          resize.disconnect();
          changes.disconnect();
          return { retained: node.isConnected, resized, loading };
        };
      });
      for (let poll = 0; poll < 2; poll++) {
        const read = await page.waitForResponse(response => response.request().method() === "GET"
          && new URL(response.url()).pathname === `/api/capa/${report.report_id}/root-cause-verifications`,
          { timeout: 8000 });
        expect(read.status()).toBe(200);
        expect(await read.finished()).toBeNull();
      }
      await expect(content).toBeVisible();
      expect(await observation.evaluate(finish => finish())).toEqual({ retained: true, resized: false, loading: false });
      expect(errors).toEqual([]);
    });
  }

  test("8D-07 空记录直接进入验证，提交结论前提示必填项", async ({ page, cases }) => {
    await openReport(page, cases.reports.analysis, "D4_ROOT_CAUSE");
    const card = byGate(page, "d4-verification-card");
    const root = page.locator("#r6-d4-root-cause");
    await expect(root).toHaveAttribute("aria-required", "true");
    const text = "定位销磨损可能导致该批次部分孔径测量结果偏大。";
    await root.fill(text);
    await root.blur();
    await expect(byGate(page, "d4-verification-new")).toBeEnabled();
    await expect(card.getByText("新增验证，记录现场如何核实根因。")).toBeVisible();
    await expect(card.locator(".ant-empty")).toHaveCount(0);
    await byGate(page, "d4-verification-new").click();
    await expect(card.getByText("暂无数据")).toHaveCount(0);
    await expect(card.locator(".ant-empty")).toHaveCount(0);
    await expect(card.getByText(/保存草稿只需验证对象/)).toBeVisible();
    await expect(byGate(page, "verification-current-root")).toHaveText(text);
    await byGate(page, "verify-pass").click();
    await expect(byGate(page, "verification-method").getByRole("combobox")).toHaveAttribute("aria-invalid", "true");
    await expect(byGate(page, "verification-method").locator(".ant-form-item-explain-error")).toHaveText("请选择验证方法");
    await expect(byGate(page, "verification-result").getByRole("textbox")).toHaveAttribute("aria-invalid", "true");
    await expect(card.getByText("请填写现场验证结果")).toBeVisible();
    await expect(byGate(page, "verification-item-0")).toHaveCount(0);

    // The same target can be saved as a draft, then completed without creating a second row.
    await byGate(page, "verify-save-draft").click();
    await byGate(page, "verification-complete-0").click();
    await expect(byGate(page, "verification-current-root")).toHaveText(text);
    await byGate(page, "verification-method").getByRole("combobox").click();
    await page.locator(".ant-select-item-option-content").filter({ hasText: /^测量$/ }).click();
    await byGate(page, "verification-result").getByRole("textbox").fill("复测定位销尺寸在公差范围内，未发现磨损。");
    await byGate(page, "verify-fail").click();
    await expect(byGate(page, "verification-conclusion-0")).toContainText("不通过");
    await expect(card.locator('[data-e2e^="verification-item-"]')).toHaveCount(1);
    await expect(root).toHaveValue(text);
  });

  test("8D-07 新建验证沿用正式根因，只有切换到其他根因才显示输入框", async ({ page, cases }) => {
    await openReport(page, cases.reports.verified, "D4_ROOT_CAUSE");
    await byGate(page, "d4-verification-new").click();
    const root = "定位销磨损造成错模，换模后漏做首件外径检查。";
    const current = byGate(page, "verification-current-root");
    const other = byGate(page, "verification-other-root");
    const input = byGate(page, "verification-root-cause").locator("textarea");
    await expect(current).toHaveText(root);
    await expect(input).toHaveCount(0);
    await other.click();
    await input.fill("另行验证的根因");
    await other.click();
    await expect(current).toHaveText(root);
    await expect(input).toHaveCount(0);
    await expect(page.locator("#r6-d4-root-cause")).toHaveValue(root);
  });

  test("8D-08 工程师为两项已验证根因分别登记永久措施后才能推进 D6", async ({ page, cases }) => {
    const report = cases.reports.corrective;
    await openReport(page, report, "D5_CORRECTION");
    const stage = byGate(page, "d5-corrective-actions");
    const description = stage.getByLabel("纠正措施", { exact: true });
    const add = stage.getByRole("button", { name: "新增措施" });
    await expect(add).toBeEnabled();
    await expect(description).toHaveCount(0);
    await add.click();
    await expect(description).toBeVisible();
    await stage.getByRole("button", { name: /取\s*消/ }).click();
    await expect(description).toHaveCount(0);
    await expect(page.locator("#r6-d5-correction")).toHaveCount(0);
    await expect(page.getByText(/^(手工措施|永久纠正措施记录)$/)).toHaveCount(0);
    const scope = { params: { factory_id: cases.factoryId } };
    const { data: participants } = await cases.admin.get<{ items: { user_id: string; username: string; display_name?: string }[] }>(
      `/capa/${report.report_id}/participants`, scope,
    );
    const owner = participants.items.find(person => person.username === "engineer");
    if (!owner) throw new Error("D5 验收工程师没有当前厂线授权");
    const actions = [
      { cause: "定位销磨损造成错模", description: "更换定位销并核对工装点检记录", verification_method: "复现换模并检查定位销的装配位置" },
      { cause: "换模后漏做首件外径检查", description: "换模后登记首件外径并复核", verification_method: "核对三个独立后续批次的首件实测记录" },
    ];
    const choose = async (label: string, option: string) => {
      const combo = stage.getByRole("combobox", { name: label });
      await combo.fill(option);
      await expect(page.getByRole("option", { name: option, exact: true })).toHaveCount(1);
      await combo.press("Enter");
      await expect(stage.getByTitle(option, { exact: true })).toBeVisible();
    };
    const savedActionIds: string[] = [];
    for (const [index, action] of actions.entries()) {
      await add.click();
      await expect(description).toHaveCount(1);
      await expect(description).toHaveValue("");
      await choose("已确认根因", action.cause);
      await choose("责任人", owner.display_name || owner.username);
      await description.fill(action.description);
      await stage.getByLabel("计划完成日期", { exact: true }).fill("2026-11-18");
      await stage.getByLabel("实施工序或范围").fill("OP20 换模");
      await stage.getByLabel("验证方法").fill(action.verification_method);
      const saved = await postFromPage<CorrectiveActionRecord>(
        page, report, "corrective-actions", stage.getByRole("button", { name: "保存措施" }),
      );
      expect(saved).toMatchObject({ ...action, owner_id: owner.user_id, planned_date: "2026-11-18", process_step: "OP20 换模" });
      savedActionIds.push(saved.action_id);
      await expect(stage.getByText(action.description, { exact: true })).toBeVisible();
      await expect(description).toHaveCount(0);
      await expect(page.locator("#r6-d5-correction")).toHaveCount(0);
      if (index === 0) await expectAdvanceBlocked(page, cases, report, "D5_CORRECTION");
    }
    await openReport(page, report, "D5_CORRECTION");
    for (const action of actions) {
      const row = stage.getByRole("article").filter({ hasText: action.description });
      await row.getByRole("button", { name: "查看执行信息" }).click();
      await expect(row).toContainText(action.cause);
      await expect(row).toContainText(action.verification_method);
    }
    const { data: recorded } = await cases.admin.get<{ items: CorrectiveActionRecord[] }>(`/capa/${report.report_id}/corrective-actions`, scope);
    expect(recorded.items.map(item => item.action_id)).toEqual(savedActionIds);
    await expectAdvanceTo(page, cases, report, "D6_VERIFICATION");
  });

  test("8D-09 工程师登记实际实施出处和三个独立批次量测后才能推进 D7", async ({ page, cases }) => {
    const report = cases.reports.effectiveness;
    await openReport(page, report, "D6_VERIFICATION");
    const stage = byGate(page, "d6-effectiveness-verifications");
    await expect(stage.getByText("尚未登记效果验证", { exact: true })).toBeVisible();
    await expectAdvanceBlocked(page, cases, report, "D6_VERIFICATION");
    await stage.getByLabel("实际实施时间（本地时间）").fill("2026-11-18T08:00");
    const references = ["PV42-JIG-CHANGE-1118", "PV42-FIRST-ARTICLE-FORM-1118"];
    await stage.getByLabel("实施证据出处").fill(references.join("\n"));
    const criteria = stage.getByRole("group", { name: "验证准则" });
    await expect(criteria.getByLabel("零件号", { exact: true })).toHaveValue("OR-PV42");
    await expect(criteria.getByLabel("图纸版本", { exact: true })).toHaveValue("B");
    await criteria.getByLabel("工序", { exact: true }).fill("OP20 换模");
    for (const [label, value] of [
      ["最少验证批数", "3"], ["每批最小样本数", "80"], ["每批允许不合格数", "0"],
      ["直径下限（mm）", "41.95"], ["直径上限（mm）", "42.05"],
    ]) await criteria.getByLabel(label, { exact: true }).fill(value);
    const lots = [41.98, 42.01, 42.02].map((diameter, index) => ({
      lot_no: `PV42-POST-CHANGE-${index + 1}`, measuredLocal: `2026-11-${21 + index}T08:00`,
      part_no: "OR-PV42", spec_revision: "B", process_step: "OP20 换模", sample_qty: 80, nonconforming_qty: 0,
      first_article_diameter_mm: diameter, reference: `PV42-RETAINED-MEASUREMENT-${index + 1}`,
    }));
    for (const [index, lot] of lots.entries()) {
      if (index > 0) await stage.getByRole("button", { name: "添加实测批次" }).click();
      for (const [label, value] of [
        ["实测批号", lot.lot_no], ["量测时间（本地时间）", lot.measuredLocal], ["实测零件号", lot.part_no],
        ["实测图纸版本", lot.spec_revision], ["实测工序", lot.process_step], ["实际样本数", String(lot.sample_qty)],
        ["实际不合格数", String(lot.nonconforming_qty)], ["首件实测直径（mm）", String(lot.first_article_diameter_mm)],
        ["原始量测出处", lot.reference],
      ]) await stage.getByLabel(label, { exact: true }).nth(index).fill(value);
    }
    const saved = await postFromPage<EffectivenessVerificationRecord>(
      page, report, "effectiveness-verifications", stage.getByRole("button", { name: "登记效果验证" }),
    );
    expect(saved).toMatchObject({
      result: "passed", issues: [], implementation_references: references,
      criteria: { minimum_lots: 3, minimum_sample_per_lot: 80, max_nonconforming_per_lot: 0, diameter_lower_mm: 41.95, diameter_upper_mm: 42.05 },
      lots: lots.map(({ measuredLocal: _local, ...lot }) => lot),
    });
    await openReport(page, report, "D6_VERIFICATION");
    await expect(stage.getByText("验证通过", { exact: true })).toBeVisible();
    await stage.getByText("查看实施出处、准则和批次实测", { exact: true }).click();
    await expect(stage.getByText(`实施出处　${references.join("、")}`, { exact: true })).toBeVisible();
    for (const lot of lots) {
      const row = stage.getByRole("listitem").filter({ hasText: lot.lot_no }).last();
      await expect(row).toContainText(`首件直径 ${lot.first_article_diameter_mm}`);
      await expect(row).toContainText(lot.reference);
    }
    await expectAdvanceTo(page, cases, report, "D7_PREVENTION");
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
    const [rejection] = await Promise.all([
      page.waitForResponse(result => result.request().method() === "POST"
        && new URL(result.url()).pathname === `/api/capa/${report.report_id}/advance`),
      submit.click(),
    ]);
    expect(rejection.ok(), await rejection.text()).toBe(true);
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
