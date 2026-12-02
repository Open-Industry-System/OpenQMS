import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import { randomUUID } from "node:crypto";
import { expect, test as base, type Page } from "@playwright/test";
import { getSeedState } from "../../fixtures/seed-state";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";
import { prepareSupplierAdmission } from "../../helpers/supplier-admission";

const lineCode = "DC-DC-100-E2E";

type MapData = {
  period: string;
  columns: { key: string }[];
  rows: {
    supplier_id: string;
    cells: { key: string; value: number | null; source: string }[];
  }[];
};
type Supplier = { supplier_id: string; supplier_no: string; name: string; factory_id: string; manufacturing_site: string };
type Case = { supplier: Supplier; period: string };

const test = base.extend<{ riskCase: Case }>({
  riskCase: async ({ page }, use) => {
    const admin = await seededSession("admin");
    const seed = await getSeedState();
    const line = seed.product_lines.find(item => item.code === lineCode);
    if (!line) throw new Error("缺少预置供应商风险产品线");
    const scope = { factory_id: line.factory_id, product_line_code: lineCode };
    const tag = randomUUID().slice(0, 8);
    const { data: supplier } = await admin.post<Supplier>("/suppliers", {
      name: `PV42 风险门禁供方 ${tag}`, short_name: `SR-${tag}`,
      manufacturing_site: "苏州制造点", product_scope: lineCode,
    }, { params: scope });
    const admission = await prepareSupplierAdmission(supplier, lineCode);
    await admission.approve();
    const { data: inspection } = await admin.post("/iqc/inspections", {
      supplier_id: supplier.supplier_id, part_no: "OR-PV42", part_revision: "B", lot_no: `SR-LOT-${tag}`,
      lot_qty: 100, sample_qty: 100, product_line_code: lineCode, inspection_mode: "quick",
      inspection_date: admission.from,
    }, { params: scope });
    const inspectionPath = `/iqc/inspections/${inspection.inspection_id}`;
    await admin.post(inspectionPath + "/start", {}, { params: scope });
    await admin.post(inspectionPath + "/judge", {
      inspection_result: "rejected", defect_qty: 5, sample_qty: 100,
      has_safety_defect: true, defect_description: "确认密封圈安全特性异常",
    }, { params: scope });
    const { data: assessment } = await admin.post(`/supplier-risk/evaluate/${supplier.supplier_id}`, {}, { params: scope });
    expect(assessment.alert_id).toBeTruthy();
    const generated = await admin.post("/supply-chain-risk-map/snapshots/generate", null, { params: scope });
    const period = generated.data.period as string;
    await page.addInitScript(({ factoryId, lineCode }) => {
      localStorage.setItem("openqms_locale", "zh-CN");
      localStorage.setItem("current_factory_id", factoryId);
      localStorage.setItem("openqms_product_line", lineCode);
    }, { factoryId: line.factory_id, lineCode });
    await use({ supplier, period });
  },
});

async function openMap(page: Page, riskCase: Case) {
  const chartErrors: string[] = [];
  page.on("pageerror", error => {
    if (/heatmap|visualmap/i.test(error.message)) chartErrors.push(error.message);
  });
  const loaded = page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.pathname.endsWith("/supply-chain-risk-map/heatmap")
      && url.searchParams.get("product_line_code") === lineCode && response.ok();
  });
  await page.goto("/supply-chain-risk-map");
  await expect(page.getByRole("heading", { name: "供应链风险地图" })).toBeVisible();
  const payload = await (await loaded).json() as MapData;
  expect(payload.period).toBe(riskCase.period);
  expect(payload.rows.some(row => row.supplier_id === riskCase.supplier.supplier_id)).toBe(true);
  return { main: page.getByRole("main"), heatmap: payload, chartErrors };
}

async function openRiskDetail(page: Page, riskCase: Case) {
  const { main, heatmap, chartErrors } = await openMap(page, riskCase);
  const graph = main.locator("canvas").first();
  await expect(graph).toBeVisible();
  expect(chartErrors, "风险热力图应可渲染，供用户点击下钻").toEqual([]);
  await graph.scrollIntoViewIfNeeded();
  const box = await graph.boundingBox();
  if (!box) throw new Error("风险热力图未绘制");
  const rowIndex = heatmap.rows.findIndex(row => row.supplier_id === riskCase.supplier.supplier_id);
  const columnIndex = heatmap.columns.findIndex(column => column.key === "risk_score");
  expect(rowIndex).toBeGreaterThanOrEqual(0);
  expect(columnIndex).toBeGreaterThanOrEqual(0);
  // The canvas renderer uses a 120/20 horizontal margin and a 40/60 vertical margin.
  const cellWidth = (box.width - 120 - 20) / heatmap.columns.length;
  const cellHeight = (box.height - 40 - 60) / heatmap.rows.length;
  await page.mouse.click(
    box.x + 120 + (columnIndex + 0.5) * cellWidth,
    box.y + box.height - 60 - (rowIndex + 0.5) * cellHeight,
  );
  await expect(main.getByText(riskCase.supplier.name, { exact: true })).toBeVisible();
  return { main, heatmap };
}

test.describe("供应商风险与证据", () => {
  test.use({ storageState: "e2e/.storage-state/admin.json" });

  test("SR-14 风险地图可打开供应商明细，分值和来源相符", async ({ page, riskCase }) => {
    const { main, heatmap } = await openRiskDetail(page, riskCase);
    const row = heatmap.rows.find(item => item.supplier_id === riskCase.supplier.supplier_id);
    const risk = row?.cells.find(cell => cell.key === "risk_score")?.value;
    expect(risk).not.toBeNull();
    expect(risk).not.toBeUndefined();
    await expect(main.getByText("风险分", { exact: true })).toBeVisible();
    await expect(main.getByText(Number(risk).toFixed(1), { exact: true }).first()).toBeVisible();
    await expect(main.getByText("风险评分", { exact: true }).first()).toBeVisible();
  });

  test("SR-14 明细显示历史规则、触发依据和任务入口", async ({ page, riskCase }) => {
    const { main } = await openRiskDetail(page, riskCase);
    await expect.soft(main.getByText(/规则版本|rule version/i).first()).toBeVisible();
    await expect.soft(main.getByText(/触发原因|预警依据|trigger reason/i).first()).toBeVisible();
    await expect(main.getByRole("link", { name: /开放任务|风险任务|open task/i }).first()).toBeVisible();
  });

  test("SR-15 下载的 Excel 保留可核对的风险证据", async ({ page, riskCase }, info) => {
    const { main } = await openMap(page, riskCase);
    await main.getByRole("button", { name: /导\s*出|export/i }).click();
    const [download] = await Promise.all([
      page.waitForEvent("download"),
      page.getByRole("menuitem", { name: /^Excel$/i }).click(),
    ]);
    const file = info.outputPath("supplier-risk-evidence.xlsx");
    await download.saveAs(file);
    await info.attach("供应商风险证据 Excel", { path: file });
    const venv = "../backend/.venv/bin/python";
    const python = process.env.E2E_REPORT_PYTHON ?? (existsSync(venv) ? venv : "python3");
    execFileSync(python, ["../backend/tests/supplier_risk/risk_workbook_gate.py", file, "--supplier", riskCase.supplier.supplier_no]);
  });
});

test.describe("供应商风险只读视角", () => {
  test.use({ storageState: "e2e/.storage-state/viewer.json" });

  test("SR-16 可以读风险地图，不能生成快照", async ({ page, riskCase }) => {
    const { main } = await openMap(page, riskCase);
    await expect(main.getByRole("button", { name: /导\s*出|export/i })).toBeVisible();
    await expect(main.getByRole("button", { name: /刷新数据|生成快照|generate snapshot/i })).toHaveCount(0);
  });

  test("SR-16 可以读预警列表，不能发起批量评估", async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem("openqms_locale", "zh-CN"));
    await page.goto("/supplier-risk");
    await expect(page.getByRole("heading", { name: "供应商风险评估" })).toBeVisible();
    await expect(page.getByText("预警列表", { exact: true })).toBeVisible();
    const action = page.getByRole("button", { name: /立即评估全部|evaluate all/i });
    await expect(action.and(page.locator("button:enabled"))).toHaveCount(0);
  });
});
