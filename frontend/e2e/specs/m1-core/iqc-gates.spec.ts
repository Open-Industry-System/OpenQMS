import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import { expect, test as base, type Page } from "../../fixtures/contrast";
import { getSeedState } from "../../fixtures/seed-state";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";

const inspectionNo = "IQC-D3-E2E-001";
const lineCode = "DC-DC-100-E2E";

type IncomingInspection = {
  inspection_id: string;
  inspection_no: string;
  supplier_id: string;
  lot_no: string;
  lot_qty: number;
  inspection_result: string;
};

const test = base.extend<{ incomingInspection: IncomingInspection }>({
  incomingInspection: async ({ page }, use) => {
    const seed = await getSeedState();
    const line = seed.product_lines.find(item => item.code === lineCode);
    if (!line) throw new Error("缺少来料检验 E2E 产品线");
    const admin = await seededSession("admin");
    const { data } = await admin.get<{ items: IncomingInspection[] }>("/iqc/inspections", {
      params: { factory_id: line.factory_id, product_line_code: lineCode, keyword: inspectionNo },
    });
    const inspection = data.items.find(item => item.inspection_no === inspectionNo);
    if (!inspection) throw new Error("缺少来料检验 E2E 种子单");
    await page.addInitScript(({ factoryId, productLine }) => {
      localStorage.setItem("openqms_locale", "zh-CN");
      localStorage.setItem("current_factory_id", factoryId);
      localStorage.setItem("openqms_product_line", productLine);
    }, { factoryId: line.factory_id, productLine: line.code });
    await use(inspection);
  },
});

async function openInspection(page: Page, incomingInspection: IncomingInspection) {
  await page.goto(`/iqc/inspections/${incomingInspection.inspection_id}`);
  const main = page.getByRole("main");
  await expect(main.getByRole("heading", { name: "检验单信息", exact: true, level: 1 })).toBeVisible();
  await expect(main.getByText(incomingInspection.inspection_no, { exact: true })).toBeVisible();
  return main;
}

test.describe("来料检验判定与历史", () => {
  test.use({ storageState: "e2e/.storage-state/admin.json" });

  test("IQC-19 默认关闭时检验详情不提供准备调查", async ({ page, incomingInspection }) => {
    const main = await openInspection(page, incomingInspection);
    await expect(main.getByRole("button", { name: "准备调查" })).toHaveCount(0);
  });

  test("IQC-19 核对 D2 草稿后复制，旧版本被拒绝时清除内容", async ({ page, context, incomingInspection }) => {
    const path = `/api/iqc/inspections/${incomingInspection.inspection_id}`;
    const version = "b".repeat(64);
    const draft = "合成记录：密封圈批次 L1120 表面黑点，来料检验拒收。";
    let confirms = 0;
    await context.grantPermissions(["clipboard-read", "clipboard-write"]);
    await page.route(url => url.pathname === path, async route => {
      const detail = await route.fetch();
      await route.fulfill({ response: detail, json: { ...await detail.json(), investigation_available: true } });
    });
    await page.route(url => url.pathname === `${path}/investigations/preview`, route => route.fulfill({ json: {
      version, d2_draft: draft, gaps: [], next_step: "review_existing", can_handoff: false,
      facts: { part: "密封圈", lot: "L1120", inspection_date: "2026-12-29", observation: "表面黑点", concession_recorded: false },
      records: [{ number: incomingInspection.inspection_no, outcome: "rejected", is_reinspection: false }],
      investigations: [{ number: "SCAR-E2E-001", href: "/scars/00000000-0000-4000-8000-000000000001" }],
    } }));
    await page.route(url => url.pathname === `${path}/investigations/confirm`, route => {
      expect(route.request().postDataJSON()).toEqual({ version });
      confirms += 1;
      return confirms === 1 ? route.fulfill({ json: { d2_draft: draft } }) : route.fulfill({ status: 409 });
    });
    const main = await openInspection(page, incomingInspection);
    await main.getByRole("button", { name: "准备调查" }).click();
    const drawer = page.getByRole("dialog", { name: "来料调查建议" });
    const text = drawer.getByRole("textbox", { name: "8D D2 问题描述草稿" });
    await expect(text).toHaveValue(draft);
    await expect(drawer.getByText("表面黑点", { exact: true })).toBeVisible();
    await expect(drawer.getByRole("link", { name: "SCAR-E2E-001" })).toBeVisible();
    expect(confirms).toBe(0);
    await drawer.getByRole("button", { name: "核对后复制 D2 草稿" }).click();
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(draft);
    await drawer.getByRole("button", { name: "核对后复制 D2 草稿" }).click();
    await expect(drawer.getByText("调查资料当前不可用，请重新准备。")).toBeVisible();
    await expect(text).toHaveCount(0);
    expect(confirms).toBe(2);
  });

  test("IQC-19 复核本批并填写发起原因后，打开交接回执对应的 8D", async ({ page, incomingInspection }) => {
    const path = `/api/iqc/inspections/${incomingInspection.inspection_id}`;
    const version = "c".repeat(64);
    const lot = incomingInspection.lot_no;
    const admin = await seededSession("admin");
    const { data } = await admin.get<{ items: { report_id: string }[] }>("/capa", {
      params: { product_line_code: lineCode },
    });
    const reportId = data.items[0].report_id;
    const reason = "核对同批密封圈异常对装配的影响";
    let commands = 0;
    await page.route(url => url.pathname === path, async route => {
      const detail = await route.fetch();
      await route.fulfill({ response: detail, json: { ...await detail.json(), investigation_available: true } });
    });
    await page.route(url => url.pathname === `${path}/investigations/preview`, route => route.fulfill({ json: {
      version, d2_draft: `合成来料批次 ${lot} 抽检发现尺寸异常`, gaps: [], next_step: "check_existing",
      can_handoff: true, investigations: [],
      facts: { part: "密封圈", lot, inspection_date: "2026-12-29", observation: "尺寸异常", concession_recorded: false },
      records: [{ number: incomingInspection.inspection_no, lot, outcome: "rejected", is_reinspection: false }],
    } }));
    await page.route(url => url.pathname === `${path}/investigations/handoff`, route => {
      expect(route.request().postDataJSON()).toEqual({ version, lot_no: lot, reason });
      commands += 1;
      return route.fulfill({ json: { report_id: reportId } });
    });
    const main = await openInspection(page, incomingInspection);
    await main.getByRole("button", { name: "准备调查" }).click();
    const drawer = page.getByRole("dialog", { name: "来料调查建议" });
    const submit = drawer.getByRole("button", { name: "确认创建 8D 并带入 D2 草稿" });
    await expect(submit).toBeDisabled();
    await drawer.getByLabel("发起 8D 的原因").fill(reason);
    expect(commands).toBe(0);
    await submit.click();
    await expect(page).toHaveURL(new RegExp(`/capa/${reportId}$`));
    expect(commands).toBe(1);
  });

  test("IQC-01 新建检验单的末项可达，底部按钮始终在窗口内", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await page.addInitScript(() => localStorage.setItem("openqms_locale", "zh-CN"));
    await page.goto("/iqc/inspections");
    await page.getByRole("button", { name: "新建检验单" }).click();
    const dialog = page.getByRole("dialog", { name: "新建检验单" });
    const cancel = dialog.getByRole("button", { name: /取\s*消/ });
    const confirm = dialog.getByRole("button", { name: /确\s*定/ });
    await expect(cancel).toBeInViewport({ ratio: 1 });
    await expect(confirm).toBeInViewport({ ratio: 1 });
    const date = dialog.getByLabel("检验日期");
    await date.scrollIntoViewIfNeeded();
    await expect(date).toBeInViewport({ ratio: 1 });
    await expect(confirm).toBeInViewport({ ratio: 1 });
    await cancel.click();
    await expect(dialog).toBeHidden();
  });

  test("IQC-01 从检验列表追溯收货批及已有判定", async ({ page, incomingInspection }) => {
    await page.goto("/iqc/inspections");
    const main = page.getByRole("main");
    await expect(main.getByRole("heading", { name: "来料检验", exact: true, level: 1 })).toBeVisible();
    await expect(main.getByRole("button", { name: "新建检验单" })).toBeVisible();
    await main.getByPlaceholder("检验单号 / 物料号 / 批号").fill(inspectionNo);
    await main.getByRole("button", { name: /搜\s*索/ }).click();
    const row = main.getByRole("row").filter({ hasText: incomingInspection.inspection_no });
    await expect(row).toHaveCount(1);
    await expect(row.getByText(incomingInspection.lot_no, { exact: true })).toBeVisible();
    await row.getByRole("button", { name: "查看" }).click();
    await expect(page).toHaveURL(new RegExp(`/iqc/inspections/${incomingInspection.inspection_id}$`));
    await expect(main.getByText(incomingInspection.inspection_no, { exact: true })).toBeVisible();
    await expect(main.getByText(incomingInspection.lot_no, { exact: true })).toBeVisible();
    expect(incomingInspection.inspection_result).toBe("rejected");
    await expect(main.getByText("拒收", { exact: true })).toBeVisible();
  });

  test("IQC-09 拒收记录能看到该批实际库存状态", async ({ page, incomingInspection }) => {
    const main = await openInspection(page, incomingInspection);
    await expect(main.getByText("拒收", { exact: true })).toBeVisible();
    await expect(main.getByText(/库存状态|库存放行|inventory status/i).first()).toBeVisible();
    await expect(main.getByText(/已隔离|待核对|隔离中|held|quarantine/i).first()).toBeVisible();
  });

  test("IQC-06 页面录入真实量具及原始单位，按未舍入实测值判定", async ({ page, incomingInspection }) => {
    const seed = await getSeedState();
    const line = seed.product_lines.find(item => item.code === lineCode)!;
    const admin = await seededSession("admin");
    const scope = { params: { factory_id: line.factory_id } };
    const tag = crypto.randomUUID().slice(0, 8);
    const part = `IQC-MEASURE-${tag}`;
    const itemName = "密封圈内径实测";
    const { data: material } = await admin.post<{ material_id: string }>("/iqc/materials", {
      part_no: part, part_name: "实测门禁样品", product_line_code: lineCode,
    }, scope);
    const { data: template } = await admin.post<{ template_id: string }>("/iqc/templates", {
      material_id: material.material_id, template_name: `实测门禁 ${tag}`,
      items: [{ item_name: itemName, category: "尺寸", inspect_type: "variable", unit: "mm", sample_size: 1,
        spec_lower: 19.9, spec_upper: 20.1 }],
    }, scope);
    const gaugeNo = `GAUGE-IQC-${tag}`;
    const { data: gauge } = await admin.post<{ gauge_id: string }>("/gauges", {
      gauge_no: gaugeNo, name: "实测门禁卡尺", measuring_range: "0–30 mm", resolution: 0.001,
    }, scope);
    const certificate = `CAL-${gaugeNo}`;
    await admin.post(`/gauges/${gauge.gauge_id}/calibrations`, {
      calibration_date: new Date(Date.now() - 86_400_000).toISOString().slice(0, 10), result: "pass",
      certificate_no: certificate, next_calibration_date: new Date(Date.now() + 86_400_000).toISOString().slice(0, 10),
    }, scope);
    const { data: created } = await admin.post<IncomingInspection>("/iqc/inspections", {
      supplier_id: incomingInspection.supplier_id, product_line_code: lineCode,
      part_no: part, lot_no: `LOT-${tag}`, lot_qty: 1, inspection_mode: "detailed",
      material_id: material.material_id, template_id: template.template_id,
    }, scope);
    const path = `/iqc/inspections/${created.inspection_id}`;
    await admin.post(`${path}/start`, {}, scope);
    const main = await openInspection(page, created);
    await main.getByRole("combobox", { name: "项目名称" }).click();
    await page.getByRole("option", { name: itemName }).click();
    await main.getByLabel("样件编号", { exact: true }).fill("S-PV-001");
    await main.getByLabel("原始读数", { exact: true }).fill("2.0104");
    await main.getByLabel("读数单位", { exact: true }).fill("cm");
    await main.getByRole("combobox", { name: "实测量具" }).fill(gaugeNo);
    await page.getByRole("option", { name: `${gaugeNo} 实测门禁卡尺` }).click();
    const saved = page.waitForResponse(response => response.url().includes(`${path}/items`) && response.request().method() === "PUT");
    await main.getByRole("button", { name: "提交结果", exact: true }).click();
    expect((await saved).ok()).toBe(true);
    const { data } = await admin.get<{ items: { result: string; measurements: Record<string, unknown>[] }[] }>(path, scope);
    expect(data.items[0]).toMatchObject({ result: "fail", measurements: [{ sample_id: "S-PV-001",
      measured_value: 2.0104, unit: "cm", normalized_value: 20.104, normalized_unit: "mm",
      calibration_reference: certificate, gauge_id: gauge.gauge_id }] });
  });

  test("IQC-16 通过正式单据下载可独立打开的 Excel", async ({ page, incomingInspection }, info) => {
    const main = await openInspection(page, incomingInspection);
    const name = /(?:下载|导出).*检验报告|download.*inspection report/i;
    const downloadControl = main.getByRole("button", { name }).or(main.getByRole("link", { name }));
    await expect(downloadControl.first()).toBeVisible({ timeout: 7_000 });
    const [download] = await Promise.all([page.waitForEvent("download"), downloadControl.first().click()]);
    const file = info.outputPath("incoming-inspection-report.xlsx");
    await download.saveAs(file);
    await info.attach("检验报告 Excel", { path: file });
    const venv = "../backend/.venv/bin/python";
    const python = process.env.E2E_REPORT_PYTHON ?? (existsSync(venv) ? venv : "python3");
    execFileSync(python, [
      "../backend/tests/iqc_gates/iqc_workbook_gate.py", file,
      "--inspection", incomingInspection.inspection_no, "--legacy-lot", incomingInspection.lot_no,
    ]);
  });

  test("IQC-17 历史判定能追溯原结果及责任人", async ({ page, incomingInspection }) => {
    const main = await openInspection(page, incomingInspection);
    const name = /检验历史|判定历史|历史记录|inspection history/i;
    const historyEntry = main.getByRole("tab", { name })
      .or(main.getByRole("link", { name }))
      .or(main.getByRole("button", { name }));
    await expect(historyEntry.first()).toBeVisible({ timeout: 7_000 });
    await historyEntry.first().click();
    const history = page.getByRole("dialog", { name });
    await expect(history.getByText(/原判定|初检判定|original decision/i).first()).toBeVisible();
    await expect(history.getByText(/判定人|审批人|reviewer/i).first()).toBeVisible();
  });

  test("IQC-17 正式更正保留拒收及关联 SCAR，并生成影响复核", async ({ page, incomingInspection }) => {
    const seed = await getSeedState();
    const line = seed.product_lines.find(item => item.code === lineCode)!;
    const admin = await seededSession("admin");
    const scope = { params: { factory_id: line.factory_id } };
    const lot = `AMEND-${crypto.randomUUID()}`;
    const { data: created } = await admin.post<IncomingInspection>("/iqc/inspections", {
      supplier_id: incomingInspection.supplier_id, product_line_code: lineCode,
      part_no: "IQC-AMEND-PART", part_revision: "B", lot_no: lot, lot_qty: 500,
    }, scope);
    const path = `/iqc/inspections/${created.inspection_id}`;
    await admin.post(`${path}/start`, {}, scope);
    await admin.post(`${path}/judge`, { inspection_result: "rejected", defect_qty: 2, sample_qty: 80 }, scope);
    const { data: link } = await admin.post<{ linked_scar_id: string }>(`${path}/trigger-scar`, {}, scope);

    const main = await openInspection(page, created);
    await main.getByRole("button", { name: "检验历史", exact: true }).click();
    const history = page.getByRole("dialog", { name: "检验历史" });
    await history.getByRole("button", { name: "授权更正", exact: true }).click();
    await history.getByLabel("更正后的样本不合格件数").fill("3");
    await history.getByLabel("更正理由").fill("复核原始样件记录后确认漏记一件");
    await history.getByLabel("更正证据编号").fill("RECOUNT-IQC-E2E");
    await history.getByRole("button", { name: "提交正式更正", exact: true }).click();
    await expect(history.getByText("样本不合格件数由 2 件更正为 3 件")).toBeVisible();
    await expect(history.getByText("影响待复核", { exact: true })).toBeVisible();
    await expect(history.getByText("原判定", { exact: true })).toBeVisible();
    await expect(history.getByText("RECOUNT-IQC-E2E", { exact: true })).toBeVisible();
    await expect(history).toBeInViewport({ ratio: 1 });
    const { data: persisted } = await admin.get<{ inspection_result: string; defect_qty: number; linked_scar_id: string }>(path, scope);
    expect(persisted).toMatchObject({ inspection_result: "rejected", defect_qty: 2, linked_scar_id: link.linked_scar_id });
  });
});

test.describe("来料检验只读视角", () => {
  test.use({ storageState: "e2e/.storage-state/viewer.json" });

  test("IQC-18 只读用户能查看授权单据且没有写入入口", async ({ page, incomingInspection }) => {
    await page.goto("/iqc/inspections");
    const list = page.getByRole("main");
    await expect(list.getByRole("heading", { name: "来料检验", exact: true, level: 1 })).toBeVisible();
    await expect(list.getByRole("row").filter({ hasText: incomingInspection.inspection_no })).toBeVisible();
    await expect(list.getByRole("button", { name: "新建检验单" })).toHaveCount(0);
    const main = await openInspection(page, incomingInspection);
    await expect(main.getByRole("button", { name: /提交判定|申请复检|让步接收|关闭检验/ })).toHaveCount(0);
  });
});
