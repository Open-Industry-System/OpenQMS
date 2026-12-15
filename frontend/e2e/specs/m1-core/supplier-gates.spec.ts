import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import path from "node:path";
import { randomUUID } from "node:crypto";
import { expect, test as base, type Locator, type Page, type TestInfo } from "../../fixtures/contrast";
import { getSeedState } from "../../fixtures/seed-state";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";
import { prepareSupplierAdmission } from "../../helpers/supplier-admission";

const lineCode = "DC-DC-100-E2E";

type Supplier = {
  supplier_id: string; supplier_no: string; name: string; factory_id: string; manufacturing_site: string;
};

const test = base.extend<{
  supplier: Supplier;
  formal: { supplier: Supplier; approve: () => Promise<string>; ppapNo: string; from: string; through: string; factoryName: string };
}>({
  supplier: async ({ page }, run) => {
    const admin = await seededSession("admin");
    const seed = await getSeedState();
    const line = seed.product_lines.find(item => item.code === lineCode);
    if (!line) throw new Error("缺少供应商浏览器测试产品线");
    const tag = randomUUID().slice(0, 8);
    const { data: supplier } = await admin.post<Supplier>("/suppliers", {
      name: `PV42 苏州密封圈 ${tag}`, short_name: `PV42-${tag}`,
      manufacturing_site: "苏州制造点", product_scope: line.code,
    }, { params: { factory_id: line.factory_id } });
    await page.addInitScript(({ factoryId, productLine }) => {
      localStorage.setItem("openqms_locale", "zh-CN");
      localStorage.setItem("current_factory_id", factoryId);
      localStorage.setItem("openqms_product_line", productLine);
    }, { factoryId: line.factory_id, productLine: line.code });
    await run(supplier);
  },
  formal: async ({ supplier }, run) => {
    await run(await prepareSupplierAdmission(supplier, lineCode));
  },
});

async function openSupplier(page: Page, supplier: Supplier) {
  await page.goto("/suppliers/" + supplier.supplier_id);
  await expect(page.getByRole("heading", { name: new RegExp(supplier.name) })).toBeVisible();
  const info = page.getByRole("tabpanel", { name: "基本信息" });
  await expect(info.getByText(supplier.supplier_no, { exact: true })).toBeVisible();
}

async function openEvaluations(page: Page, supplier: Supplier) {
  await openSupplier(page, supplier);
  await page.getByRole("tab", { name: "绩效评价", exact: true }).click();
  return page.getByRole("tabpanel", { name: "绩效评价" });
}

async function readDownload(
  page: Page, control: Locator, info: TestInfo, kind: "approved" | "performance", supplier: Supplier,
  expected: { rows: Record<string, string | number>; detail?: Record<string, Record<string, string | number>> },
) {
  await expect(control).toBeEnabled();
  const [download] = await Promise.all([page.waitForEvent("download"), control.click()]);
  const file = info.outputPath(path.basename(download.suggestedFilename()));
  await download.saveAs(file);
  await info.attach("供应商 Excel 导出", { path: file });
  await page.close();
  const venv = "../backend/.venv/bin/python";
  const python = process.env.E2E_REPORT_PYTHON ?? (existsSync(venv) ? venv : "python3");
  execFileSync(python, [
    "../backend/tests/supplier/supplier_workbook_gate.py", file,
    "--kind", kind, "--supplier", supplier.supplier_no, "--expected-json", JSON.stringify(expected),
  ]);
}

test.describe("质量负责人", () => {
  test.use({ storageState: "e2e/.storage-state/manager.json" });

  test("SUP-02 已批准供应商显示具体制造地点和供货范围", async ({ page, formal }) => {
    await openSupplier(page, formal.supplier);
    await page.getByRole("button", { name: "正式批准准入" }).click();
    const form = page.getByRole("dialog", { name: "正式批准准入" });
    await expect(form.getByLabel("物料编号")).toHaveValue("OR-PV42");
    await form.getByRole("combobox", { name: "PPAP" }).click();
    await page.getByText(formal.ppapNo, { exact: true }).click();
    const [decision] = await Promise.all([
      page.waitForResponse(response => response.request().method() === "POST" && response.url().includes("/confirm-approved")),
      form.getByRole("button", { name: /确\s*认/ }).click(),
    ]);
    expect(decision.ok(), await decision.text()).toBeTruthy();
    await openSupplier(page, formal.supplier);
    const details = page.getByRole("main");
    await expect.soft(details.getByText(/制造地点|manufacturing site/i).first()).toBeVisible();
    await expect(details.getByText(/批准供货范围|获批供货范围|approved supply scope/i).first()).toBeVisible();
    await expect(details.getByText("OR-PV42 · B · 客户 A", { exact: true })).toBeVisible();
    await expect(details.getByText(formal.ppapNo, { exact: false }).first()).toBeVisible();
  });

  test("SUP-11 预览分别应用三个维度的权重，满分为 80", async ({ page, supplier }) => {
    const evaluations = await openEvaluations(page, supplier);
    const sliders = evaluations.getByRole("slider");
    await expect(sliders).toHaveCount(3);
    const preview = evaluations.getByText(/预计得分|estimated score/i).first();
    // Defaults are 80 points each. Raising each dimension by 20 adds 7, 6, then 3.
    for (const [index, score] of [71, 77, 80].entries()) {
      const slider = sliders.nth(index);
      await slider.press("End");
      await expect(slider).toHaveAttribute("aria-valuenow", "100");
      await expect(preview).toContainText(new RegExp(String(score) + "(?:\\.0+)?$"));
    }
  });

  test("SUP-12 定期评价可提交给授权人员复核", async ({ page, supplier }) => {
    const evaluations = await openEvaluations(page, supplier);
    await expect(evaluations.getByText("新建评价", { exact: true })).toBeVisible();
    await evaluations.getByLabel("评价周期").fill("2026-Q4");
    await evaluations.getByRole("combobox", { name: "评价类型" }).click();
    await page.getByText("季度评价", { exact: true }).click();
    const endpoint = `/api/suppliers/${supplier.supplier_id}/evaluations`;
    const [submitted] = await Promise.all([
      page.waitForResponse(response => response.request().method() === "POST" && new URL(response.url()).pathname === endpoint),
      evaluations.getByRole("button", { name: "提交复核" }).click(),
    ]);
    expect(submitted.ok(), await submitted.text()).toBeTruthy();
    const record = await submitted.json();
    expect(record.status).toBe("pending_review");

    await expect(evaluations.getByText("待复核", { exact: true })).toBeVisible();
    const [approved] = await Promise.all([
      page.waitForResponse(response => response.request().method() === "POST"
        && new URL(response.url()).pathname === `${endpoint}/${record.eval_id}/decision`),
      evaluations.getByRole("button", { name: "批准评价" }).click(),
    ]);
    expect(approved.ok(), await approved.text()).toBeTruthy();
    await expect(evaluations.getByText("已批准评价", { exact: false })).toBeVisible();
  });
});

test.describe("管理员导出", () => {
  test.use({ storageState: "e2e/.storage-state/admin.json" });

  test("SUP-15 供方清单下载后能核对批准范围", async ({ page, formal }, info) => {
    const { supplier } = formal;
    const approvalNo = await formal.approve();
    await page.goto("/suppliers");
    const main = page.getByRole("main");
    await main.getByPlaceholder(/搜索名称|search.*name/i).fill(supplier.name);
    await main.getByRole("button", { name: /查\s*询|搜\s*索|search/i }).click();
    await expect(main.getByRole("row").filter({ hasText: supplier.supplier_no })).toBeVisible();
    const control = main.getByRole("button", { name: /导\s*出|export/i });
    await readDownload(page, control, info, "approved", supplier, { rows: {
      "制造地点": supplier.manufacturing_site, "收货工厂": formal.factoryName, "产品线": lineCode,
      "物料": "OR-PV42", "物料版本": "B", "适用客户": "客户 A", "状态": "已批准",
      "批准单号": approvalNo, "生效日期": formal.from, "有效期至": formal.through,
    } });
  });

  test("SUP-15 绩效报表下载后能核对原始指标与规则依据", async ({ page, supplier }, info) => {
    const admin = await seededSession("admin");
    const scope = { params: { factory_id: supplier.factory_id } };
    const lot = `LOT-${randomUUID().slice(0, 8)}`;
    const { data: inspection } = await admin.post("/iqc/inspections", {
      supplier_id: supplier.supplier_id, part_no: "OR-PV42", part_revision: "B", lot_no: lot,
      lot_qty: 100, sample_qty: 100, product_line_code: lineCode, inspection_mode: "quick",
      inspection_date: new Date().toISOString().slice(0, 10),
    }, scope);
    await admin.post(`/iqc/inspections/${inspection.inspection_id}/start`, {}, scope);
    await admin.post(`/iqc/inspections/${inspection.inspection_id}/judge`, {
      inspection_result: "accepted", defect_qty: 0, sample_qty: 100,
    }, scope);
    const evalPath = `/suppliers/${supplier.supplier_id}/evaluations`;
    const { data: evaluation } = await admin.post(evalPath, {
      eval_period: "2026-Q4", eval_type: "quarterly", quality_score: 100, delivery_score: 100, service_score: 100,
      status: "pending_review",
    }, scope);
    await admin.post(`${evalPath}/${evaluation.eval_id}/decision`, { action: "approve", version: evaluation.version }, scope);
    await page.goto("/suppliers/quality");
    const main = page.getByRole("main");
    await expect(main.getByRole("heading", { name: "供应商质量管理", exact: true })).toBeVisible();
    const control = main.getByRole("button", { name: /导出报表|export.*report/i });
    await readDownload(page, control, info, "performance", supplier, {
      rows: { "评价周期": "2026-Q4", "收货件数": 100, "确认不合格件数": 0, "PPM": 0, "规则版本": "SUP-V1", "总分": 80, "评级": "A" },
      detail: { "收货明细": { "来料批次": lot, "收货件数": 100, "确认不合格件数": 0, "检验依据": inspection.inspection_no } },
    });
  });
});

test.describe("只读用户", () => {
  test.use({ storageState: "e2e/.storage-state/viewer.json" });

  test("SUP-16 能读已授权档案和绩效，不能编辑或暂停", async ({ page, supplier }) => {
    await openSupplier(page, supplier);
    const writeActions = page.getByRole("button", {
      name: /编\s*辑|暂停合作|批准准入|恢复合作|编辑证书|提交评价|提交复核|批准评价|submit.*review/i,
    });
    await expect(writeActions.and(page.locator("button:enabled"))).toHaveCount(0);
    await page.getByRole("tab", { name: "绩效评价", exact: true }).click();
    await expect(page.getByText("历史评价记录", { exact: true })).toBeVisible();
    await expect(writeActions.and(page.locator("button:enabled"))).toHaveCount(0);
  });
});
