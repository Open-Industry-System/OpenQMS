import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import path from "node:path";
import { expect, test as base, type Locator, type Page, type TestInfo } from "@playwright/test";
import { getSeedState } from "../../fixtures/seed-state";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";

const supplierNo = "D3-SUP-E2E-001";
const lineCode = "DC-DC-100-E2E";

type Supplier = { supplier_id: string; supplier_no: string; name: string };

const test = base.extend<{ supplier: Supplier }>({
  supplier: async ({ page }, run) => {
    const admin = await seededSession("admin");
    const seed = await getSeedState();
    const line = seed.product_lines.find(item => item.code === lineCode);
    if (!line) throw new Error("缺少供应商浏览器测试产品线");
    const { data } = await admin.get("/suppliers", {
      params: { factory_id: line.factory_id, search: "D3 E2E Supplier" },
    });
    const supplier = (data.items as Supplier[]).find(item => item.supplier_no === supplierNo);
    if (!supplier) throw new Error("缺少供应商浏览器测试的预置供应商");
    await page.addInitScript(({ factoryId, productLine }) => {
      localStorage.setItem("openqms_locale", "zh-CN");
      localStorage.setItem("current_factory_id", factoryId);
      localStorage.setItem("openqms_product_line", productLine);
    }, { factoryId: line.factory_id, productLine: line.code });
    await run(supplier);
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
    "--kind", kind, "--supplier", supplier.supplier_no, "--schema-only",
  ]);
}

test.describe("质量负责人", () => {
  test.use({ storageState: "e2e/.storage-state/manager.json" });

  test("SUP-02 已批准供应商显示具体制造地点和供货范围", async ({ page, supplier }) => {
    await openSupplier(page, supplier);
    const details = page.getByRole("main");
    await expect.soft(details.getByText(/制造地点|manufacturing site/i).first()).toBeVisible();
    await expect(details.getByText(/批准供货范围|获批供货范围|approved supply scope/i).first()).toBeVisible();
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
    await expect(evaluations.getByRole("button", { name: /提交复核|提交审核|提交评审|送审|submit.*review/i }),
      "编制完成的评价应可送复核").toBeVisible();
  });
});

test.describe("管理员导出", () => {
  test.use({ storageState: "e2e/.storage-state/admin.json" });

  test("SUP-15 供方清单下载后能核对批准范围", async ({ page, supplier }, info) => {
    await page.goto("/suppliers");
    const main = page.getByRole("main");
    await main.getByPlaceholder(/搜索名称|search.*name/i).fill(supplier.name);
    await main.getByRole("button", { name: /查\s*询|搜\s*索|search/i }).click();
    await expect(main.getByRole("row").filter({ hasText: supplier.supplier_no })).toBeVisible();
    const control = main.getByRole("button", { name: /导\s*出|export/i });
    await readDownload(page, control, info, "approved", supplier);
  });

  test("SUP-15 绩效报表下载后能核对原始指标与规则依据", async ({ page, supplier }, info) => {
    await page.goto("/suppliers/quality");
    const main = page.getByRole("main");
    await expect(main.getByRole("heading", { name: "供应商质量管理", exact: true })).toBeVisible();
    const control = main.getByRole("button", { name: /导出报表|export.*report/i });
    await readDownload(page, control, info, "performance", supplier);
  });
});

test.describe("只读用户", () => {
  test.use({ storageState: "e2e/.storage-state/viewer.json" });

  test("SUP-16 能读已授权档案和绩效，不能编辑或暂停", async ({ page, supplier }) => {
    await openSupplier(page, supplier);
    const writeActions = page.getByRole("button", {
      name: /编\s*辑|暂停合作|批准准入|恢复合作|编辑证书|提交评价|submit.*review/i,
    });
    await expect(writeActions.and(page.locator("button:enabled"))).toHaveCount(0);
    await page.getByRole("tab", { name: "绩效评价", exact: true }).click();
    await expect(page.getByText("历史评价记录", { exact: true })).toBeVisible();
    await expect(writeActions.and(page.locator("button:enabled"))).toHaveCount(0);
  });
});
