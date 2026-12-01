import { expect, test as base, type Page } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import path from "node:path";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";
import { getSeedState } from "../../fixtures/seed-state";

const productLine = "DC-DC-100-E2E";
const readings = [0.051, 0.052, 0.053, 0.054, 0.055, 0.055, 0.056, 0.057, 0.058, 0.059];
const accepts = /验收通过|确认结论|确认通过|accept|confirm conclusion/i;
const rejects = /^(不通过|验收不通过|reject)$/i;
const exportName = /导出|下载.*(报告|文件)|生成.*(报告|文件)|export|download/i;

const test = base.extend<{
  study: { id: string; number: string; title: string; gaugeNo: string; factory: string };
}>({
  study: async ({ page }, run) => {
    const engineer = await seededSession("engineer");
    const suffix = randomUUID().slice(0, 8);
    const gaugeNo = `MSA-G-${suffix}`;
    const title = `OP20 PC-20 位移量仪偏倚研究 ${suffix}`;
    const seed = await getSeedState();
    const factory = seed.factories.find(f => f.id === seed.product_lines.find(p => p.code === productLine)?.factory_id);
    if (!factory) throw new Error("缺少 MSA 浏览器测试工厂");

    const { data: gauge } = await engineer.post("/gauges", {
      gauge_no: gaugeNo, name: "位移量仪", measuring_range: "0–0.20 mm", resolution: 0.001,
    });
    try {
      const { data } = await engineer.post("/msa/bias", {
        title, gauge_id: gauge.gauge_id, characteristic_name: "PC-20 导向套定位间隙", unit: "mm",
        reference_value: 0.050, sample_size: readings.length,
      });
      const id: string = data.study_id;
      const entity = `/msa/bias/${id}`;
      try {
        await engineer.post(`${entity}/measurements`, {
          measurements: readings.map((value, index) => ({ sequence_no: index + 1, value })),
        });
        await page.addInitScript(code => {
          localStorage.setItem("openqms_locale", "zh-CN");
          localStorage.setItem("openqms_product_line", code);
        }, productLine);
        await run({ id, number: data.study_no, title, gaugeNo, factory: factory.name });
      } finally {
        await engineer.delete(entity);
      }
    } finally {
      await engineer.delete(`/gauges/${gauge.gauge_id}`);
    }
  },
});

test.use({ storageState: "e2e/.storage-state/engineer.json" });

async function compute(page: Page, study: { id: string; title: string }) {
  await page.goto(`/msa/studies/bias/${study.id}`);
  await expect(page.getByRole("heading", { level: 1 }).filter({ hasText: study.title })).toBeVisible();
  await page.getByRole("tab", { name: /分析结果|results/i }).click();
  const [reply] = await Promise.all([
    page.waitForResponse(r => r.url().endsWith(`/api/msa/bias/${study.id}/compute`) && r.request().method() === "POST"),
    page.getByRole("button", { name: /计算结果|计算|compute/i }).click(),
  ]);
  expect(reply.ok(), await reply.text()).toBe(true);
  await expect(page.getByText(/^\+?0\.0050?(?:\s*mm)?$/)).toBeVisible();
}

test("MSA-08 工程师计算十次读数的偏倚并核对结果", async ({ page, study }) => {
  await compute(page, study);
  const engineer = await seededSession("engineer");
  const { data } = await engineer.get(`/msa/bias/${study.id}/result`);
  expect(data.mean).toBeCloseTo(0.055, 8);
  expect(data.bias).toBeCloseTo(0.005, 8);
  expect(data.lower_ci).toBeCloseTo(0.003153, 5);
  expect(data.upper_ci).toBeCloseTo(0.006847, 5);
});

test("MSA-12 工程师能提交研究，由质量负责人确认正式结论", async ({ page, study }) => {
  await compute(page, study);
  await expect.soft(page.getByRole("button", { name: accepts }), "工程师无确认通过权限").toBeHidden();
  await expect.soft(page.getByRole("button", { name: rejects }), "工程师无确认不通过权限").toBeHidden();
  await expect(page.getByRole("button", { name: /提交复核|提交确认|提交审批|submit for review/i }),
    "计算后的研究应可提交给负责人").toBeVisible();
});

test("MSA-13 研究报告能下载并在页面关闭后独立读取", async ({ page, study }, info) => {
  await compute(page, study);
  const exportButton = page.getByRole("button", { name: exportName }).or(page.getByRole("link", { name: exportName })).first();
  await expect(exportButton, "结果页应提供独立研究报告的下载入口").toBeVisible();
  const [download] = await Promise.all([page.waitForEvent("download"), exportButton.click()]);
  const file = info.outputPath(path.basename(download.suggestedFilename()));
  await download.saveAs(file);
  await info.attach("MSA 报告", { path: file });
  await page.close();
  execFileSync("python3", [
    "../backend/tests/msa/msa_report_gate.py", file, "--draft",
    "--study-no", study.number, "--factory", study.factory, "--gauge-no", study.gaugeNo,
  ]);
});
