import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import path from "node:path";
import { expect, test as base, type Page } from "@playwright/test";
import { getSeedState } from "../../fixtures/seed-state";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";

const productLine = "DC-DC-100-E2E";
const basePath = "/spc/inspection-characteristics";
const processName = "OP20 密封圈装配";
const ruleVersion = "RULE-PV42-V1";
const groups = [
  [0.044, 0.050, 0.056],
  [0.041, 0.050, 0.059],
  [0.047, 0.050, 0.053],
  [0.064, 0.065, 0.066],
  [0.021, 0.025, 0.104],
];

type Chart = {
  id: string;
  code: string;
  name: string;
  factory: string;
  lineName: string;
  addMonitoringSamples: () => Promise<void>;
};

const test = base.extend<{ chart: Chart }>({
  chart: async ({ page }, run) => {
    const admin = await seededSession("admin");
    const seed = await getSeedState();
    const line = seed.product_lines.find(item => item.code === productLine);
    const factory = seed.factories.find(item => item.id === line?.factory_id);
    if (!line || !factory) throw new Error("缺少 SPC 浏览器测试工厂或产品线");
    const name = `PC-20 导向套定位间隙 ${randomUUID().slice(0, 8)}`;
    const options = { params: { factory_id: factory.id } };
    const { data } = await admin.post(basePath, {
      product_line: line.code,
      process_name: processName,
      characteristic_name: name,
      chart_type: "xbar_r",
      subgroup_size: 3,
      spec_upper: 0.10,
      spec_lower: 0.020,
      unit: "mm",
      spec_version: "SPEC-PV42-V1",
      rules_version: ruleVersion,
      rules_config: Object.fromEntries(Array.from({ length: 8 }, (_, index) => [`rule_${index + 1}`, index === 0])),
    }, options);
    const id: string = data.ic_id;
    const url = `${basePath}/${id}`;
    const addSample = async (index: number) => {
      await admin.post(`${url}/samples`, {
        batch_no: `SPC-G0${index + 1}`,
        sampled_at: `2026-06-08T${String(8 + index).padStart(2, "0")}:00:00Z`,
        values: groups[index],
        sample_key: `SPC-G0${index + 1}`,
        unit: "mm",
      }, options);
    };
    try {
      for (const index of [0, 1, 2]) await addSample(index);
      await page.addInitScript(({ lineCode, factoryId }) => {
        localStorage.setItem("openqms_locale", "zh-CN");
        localStorage.setItem("openqms_product_line", lineCode);
        localStorage.setItem("current_factory_id", factoryId);
      }, { lineCode: line.code, factoryId: factory.id });
      await run({
        id, code: data.ic_code, name, factory: factory.name, lineName: line.name,
        addMonitoringSamples: async () => {
          await admin.post(`${url}/lock-limits`, { locked: true }, options);
          for (const index of [3, 4]) await addSample(index);
        },
      });
    } finally {
      await admin.delete(url, options);
    }
  },
});

async function openChart(page: Page, chart: Chart) {
  await page.goto(`/spc/${chart.id}`);
  await expect(page.getByRole("heading", { name: chart.name, exact: true })).toBeVisible();
}

test.describe("工程师", () => {
  test.use({ storageState: "e2e/.storage-state/engineer.json" });

  test("SPC-04 样本更正入口要求记录原因", async ({ page, chart }) => {
    await openChart(page, chart);
    await page.getByRole("tab", { name: "数据录入", exact: true }).click();
    await page.getByRole("tab", { name: "历史数据", exact: true }).click();
    const sample = page.getByRole("row").filter({ hasText: "SPC-G01" });
    await expect(sample).toBeVisible();
    const correct = sample.getByRole("button", { name: /更正|修正|correct/i });
    await expect(correct, "有原始读数的历史样本应可发起更正").toBeVisible();
    await correct.click();
    const dialog = page.getByRole("dialog");
    const cause = dialog.getByRole("textbox", { name: /更正原因|修正理由|reason/i });
    await expect(cause).toBeVisible();
    await dialog.getByRole("button", { name: /保存|提交|确认|save|submit/i }).click();
    await expect(dialog.getByText(/请输入.*原因|理由.*必填|reason.*required/i)).toBeVisible();
  });

  test("SPC-07 工程师可以查看试算图，无权启用正式控制限", async ({ page, chart }) => {
    await openChart(page, chart);
    await expect(page.getByRole("tab", { name: "控制图", exact: true })).toBeVisible();
    const activation = page.getByRole("button", { name: /锁定控制限|启用正式控制限|activate/i });
    await expect(activation.and(page.locator("button:enabled")), "编辑角色不能启用控制限").toHaveCount(0);
  });

  test("SPC-12 接手告警后保留未关闭状态", async ({ page, chart }) => {
    await chart.addMonitoringSamples();
    await openChart(page, chart);
    await page.getByRole("tab", { name: "告警记录", exact: true }).click();
    const row = page.getByRole("row").filter({ has: page.getByText("未处理", { exact: true }) }).first();
    const [reply] = await Promise.all([
      page.waitForResponse(response => response.request().method() === "POST"
        && /\/api\/spc\/alarms\/[^/]+\/acknowledge(?:\?|$)/.test(response.url())),
      row.getByRole("button", { name: /确认(?:接手)?$|接手$/ }).click(),
    ]);
    expect(reply.ok(), await reply.text()).toBe(true);
    const alarm = await reply.json();
    expect(alarm.acknowledged_by_id).toBeTruthy();
    expect(alarm.acknowledged_at).toBeTruthy();
    expect(alarm.status).not.toBe("closed");
    await expect(page.getByText(/^(已确认|待处置|已接手)$/).first()).toBeVisible();
  });

  test("SPC-12 告警提供反应计划和恢复证据入口", async ({ page, chart }) => {
    await chart.addMonitoringSamples();
    await openChart(page, chart);
    await page.getByRole("tab", { name: "告警记录", exact: true }).click();
    const alarmPanel = page.getByRole("tabpanel", { name: "告警记录" });
    await expect(alarmPanel.getByText("未处理", { exact: true }).first()).toBeVisible();
    await expect(alarmPanel.getByRole("button", { name: /处置|反应计划|恢复证据|reaction plan/i }).first(),
      "告警应该能进入处置和恢复证据记录流程").toBeVisible();
  });

  test("SPC-15 下载结果并在关闭页面后独立复算", async ({ page, chart }, info) => {
    await chart.addMonitoringSamples();
    await openChart(page, chart);
    await page.getByRole("tab", { name: "过程能力", exact: true }).click();
    const exportName = /导出|下载.*(报告|文件)|export|download/i;
    const exportControl = page.getByRole("button", { name: exportName })
      .or(page.getByRole("link", { name: exportName })).first();
    await expect(exportControl, "有采样和告警的控制图应可导出完整结果").toBeVisible();
    const [download] = await Promise.all([page.waitForEvent("download"), exportControl.click()]);
    const file = info.outputPath(path.basename(download.suggestedFilename()));
    await download.saveAs(file);
    await info.attach("SPC 监控结果", { path: file });
    await page.close();
    execFileSync("python3", [
      "../backend/tests/spc/spc_report_gate.py", file,
      "--chart", chart.code, "--factory", chart.factory, "--product-line", chart.lineName,
      "--rules-version", ruleVersion, "--characteristic", chart.name,
    ]);
  });
});

test.describe("只读用户", () => {
  test.use({ storageState: "e2e/.storage-state/viewer.json" });

  test("SPC-16 只读用户能查看获授权控制图，无权提交样本", async ({ page, chart }) => {
    await openChart(page, chart);
    await page.getByRole("tab", { name: "数据录入", exact: true }).click();
    await page.getByRole("tab", { name: "历史数据", exact: true }).click();
    await expect(page.getByRole("row").filter({ hasText: "SPC-G01" })).toBeVisible();
    await page.getByRole("tab", { name: "单批录入", exact: true }).click();
    const submit = page.getByRole("button", { name: "提交批次", exact: true });
    await expect(submit.and(page.locator("button:enabled"))).toHaveCount(0);
  });
});
