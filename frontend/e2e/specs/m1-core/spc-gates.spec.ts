import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import path from "node:path";
import { expect, test as base, type Page } from "../../fixtures/contrast";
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

  test("SPC-03 U 图可以录入同一检验单位上的多个缺陷", async ({ page }) => {
    const admin = await seededSession("admin");
    const seed = await getSeedState();
    const line = seed.product_lines.find(item => item.code === productLine);
    if (!line) throw new Error("缺少 SPC 浏览器测试产品线");
    const options = { params: { factory_id: line.factory_id } };
    const name = `SC-20 密封圈缺陷数 ${randomUUID().slice(0, 8)}`;
    const { data } = await admin.post(basePath, {
      product_line: line.code, process_name: processName, characteristic_name: name,
      chart_type: "u", subgroup_size: 1, spec_upper: 10, spec_lower: 0,
    }, options);
    try {
      await page.addInitScript(({ code, factory }) => {
        localStorage.setItem("openqms_locale", "zh-CN");
        localStorage.setItem("openqms_product_line", code);
        localStorage.setItem("current_factory_id", factory);
      }, { code: line.code, factory: line.factory_id });
      await page.goto(`/spc/${data.ic_id}`);
      await expect(page.getByRole("heading", { name, exact: true })).toBeVisible();
      await expect(page.getByText(/有效子组不足/)).toBeVisible();
      await page.getByRole("tab", { name: "数据录入", exact: true }).click();
      await page.getByPlaceholder(/BATCH-/).fill("U-MULTIPLE-DEFECTS");
      await page.getByRole("spinbutton", { name: "检验数量 n" }).fill("2");
      await page.getByRole("spinbutton", { name: "不合格品数/缺陷数" }).fill("5");
      const [response] = await Promise.all([
        page.waitForResponse(reply => reply.request().method() === "POST" && reply.url().includes(`/spc/inspection-characteristics/${data.ic_id}/samples`)),
        page.getByRole("button", { name: "提交批次", exact: true }).click(),
      ]);
      expect(response.ok(), await response.text()).toBe(true);
      expect(await response.json()).toMatchObject({ inspected_count: 2, defect_count: 5 });
      await page.getByRole("tab", { name: "历史数据", exact: true }).click();
      await expect(page.getByRole("row").filter({ hasText: "U-MULTIPLE-DEFECTS" })).toBeVisible();
    } finally {
      await admin.delete(`${basePath}/${data.ic_id}`, options);
    }
  });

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
    await dialog.getByRole("button", { name: /保\s*存/ }).click();
    await expect(dialog.getByText(/请输入.*原因|理由.*必填|reason.*required/i)).toBeVisible();
    await cause.fill("检查量测原始记录后更正第一个读数");
    await dialog.getByRole("spinbutton", { name: "读数 1" }).fill("0.043");
    // Let the user open the sample before the real chart refresh can finish.
    const view = page.waitForRequest(request =>
      request.method() === "GET" && request.url().includes(`/${chart.id}/samples/`));
    await page.route(`**/${chart.id}/chart-data*`, async route => {
      await view;
      await route.continue();
    }, { times: 1 });
    const [correction] = await Promise.all([
      page.waitForResponse(response => response.request().method() === "POST" && response.url().endsWith("/corrections")),
      dialog.getByRole("button", { name: /保\s*存/ }).click(),
    ]);
    expect(correction.ok(), await correction.text()).toBe(true);
    const saved = await correction.json();
    expect(saved).toMatchObject({ values: [0.043, 0.05, 0.056] });
    await expect(dialog).toBeHidden();
    await sample.getByRole("button", { name: "查看样本" }).click();
    expect(new URL((await view).url()).pathname).toBe(`/api${basePath}/${chart.id}/samples/${saved.batch_id}`);
    await expect(dialog.getByText(/SPC-G01 · 0\.043/)).toBeVisible();
    await expect(dialog.getByText(/上次读数 0\.044/)).toBeVisible();
    await expect(sample.getByRole("cell", { name: "0.013", exact: true })).toBeVisible();
  });

  test("SPC-07 工程师可以查看试算图，无权启用正式控制限", async ({ page, chart }) => {
    await openChart(page, chart);
    await expect(page.getByRole("tab", { name: "控制图", exact: true })).toBeVisible();
    const activation = page.getByRole("button", { name: /锁定控制限|启用正式控制限|activate/i });
    await expect(activation.and(page.locator("button:enabled")), "编辑角色不能启用控制限").toHaveCount(0);
  });

  test("SPC-10 可从页面按单侧规格建图", async ({ page }) => {
    const seed = await getSeedState();
    const line = seed.product_lines.find(item => item.code === productLine);
    if (!line) throw new Error("缺少 SPC 浏览器测试产品线");
    await page.addInitScript(({ code, factory }) => {
      localStorage.setItem("openqms_locale", "zh-CN");
      localStorage.setItem("openqms_product_line", code);
      localStorage.setItem("current_factory_id", factory);
    }, { code: line.code, factory: line.factory_id });
    await page.goto("/spc");
    await page.getByRole("button", { name: "新建检验特性" }).click();
    const dialog = page.getByRole("dialog", { name: "新建检验特性" });
    const feature = `单侧规格 ${randomUUID().slice(0, 8)}`;
    await dialog.getByLabel("过程名称").fill(processName);
    await dialog.getByLabel("特性名称").fill(feature);
    await dialog.getByRole("spinbutton", { name: "规格上限" }).fill("0.1");
    await dialog.getByLabel("量测单位").fill("mm");
    const [saved] = await Promise.all([
      page.waitForResponse(response => response.request().method() === "POST" && response.url().endsWith("/spc/inspection-characteristics")),
      dialog.getByRole("button", { name: /确\s*定/ }).click(),
    ]);
    expect(saved.ok(), await saved.text()).toBe(true);
    const chart = await saved.json();
    try {
      expect(chart).toMatchObject({ spec_upper: 0.1, spec_lower: null, unit: "mm", product_line: line.code });
      await expect(page.getByRole("heading", { name: feature, exact: true })).toBeVisible();
    } finally {
      const admin = await seededSession("admin");
      await admin.delete(`${basePath}/${chart.ic_id}`, { params: { factory_id: line.factory_id } });
    }
  });

  test("SPC-12 接手告警后保留未关闭状态", async ({ page, chart }) => {
    await chart.addMonitoringSamples();
    await openChart(page, chart);
    await page.getByRole("tab", { name: "告警记录", exact: true }).click();
    const row = page.getByRole("row").filter({ has: page.getByText("未处理", { exact: true }) }).first();
    await expect(row.getByText("V1", { exact: true })).toBeVisible();
    const [reply] = await Promise.all([
      page.waitForResponse(response => response.request().method() === "POST"
        && /\/api\/spc\/alarms\/[^/]+\/acknowledge(?:\?|$)/.test(response.url())),
      row.getByRole("button", { name: /确认(?:接手)?$|接手$/ }).click(),
    ]);
    expect(reply.ok(), await reply.text()).toBe(true);
    const alarm = await reply.json();
    expect(alarm.acknowledged_by_id).toBeTruthy();
    expect(alarm.acknowledged_at).toBeTruthy();
    expect(alarm.control_limit_snapshot_id).toBeTruthy();
    expect(alarm.status).not.toBe("closed");
    await expect(page.getByText(/^(已确认|待处置|已接手)$/).first()).toBeVisible();
  });

  test("SPC-12 告警提供反应计划和恢复证据入口", async ({ page, chart, browser, watchContrast, baseURL }) => {
    await chart.addMonitoringSamples();
    await openChart(page, chart);
    await page.getByRole("tab", { name: "告警记录", exact: true }).click();
    const alarmPanel = page.getByRole("tabpanel", { name: "告警记录" });
    const open = alarmPanel.getByRole("row").filter({ has: page.getByText("未处理", { exact: true }) }).first();
    await open.getByRole("button", { name: "处置与恢复证据", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "处置与恢复证据" });
    await expect(dialog.getByText("控制计划反应措施")).toBeVisible();
    await expect(dialog.getByText(/请接手告警/)).toBeVisible();
    await dialog.getByRole("button", { name: /close/i }).click();
    await open.getByRole("button", { name: /确认(?:接手)?$/ }).click();
    const acknowledged = alarmPanel.getByRole("row").filter({ has: page.getByText("已确认", { exact: true }) });
    await acknowledged.getByRole("button", { name: "处置与恢复证据", exact: true }).click();
    const evidence = {
      "遏制与隔离措施": "暂停工装并隔离受影响批次", "异常原因": "量测夹具定位不正", "处置责任人": "质量工程师",
      "复测记录编号": "SPC-RECHECK-1", "恢复证据": "量具复核原单支持恢复生产",
    };
    for (const [label, value] of Object.entries(evidence)) await dialog.getByLabel(label).fill(value);
    const deadline = new Date(Date.now() + 86_400_000);
    const local = new Date(deadline.getTime() - deadline.getTimezoneOffset() * 60_000);
    await dialog.getByLabel("处置期限").fill(local.toISOString().slice(0, 16));
    await dialog.getByRole("button", { name: "提交处置复核" }).click();
    await expect(alarmPanel.getByText("待复核", { exact: true })).toBeVisible();

    const manager = await browser.newContext({ baseURL, storageState: "e2e/.storage-state/manager.json" });
    try {
      const managerPage = await watchContrast(await manager.newPage());
      await managerPage.addInitScript((line) => {
        localStorage.setItem("openqms_locale", "zh-CN");
        localStorage.setItem("openqms_product_line", line);
      }, productLine);
      await openChart(managerPage, chart);
      await managerPage.getByRole("tab", { name: "告警记录", exact: true }).click();
      const pending = managerPage.getByRole("row").filter({ has: managerPage.getByText("待复核", { exact: true }) });
      await pending.getByRole("button", { name: "处置与恢复证据", exact: true }).click();
      const review = managerPage.getByRole("dialog", { name: "处置与恢复证据" });
      await expect(review.getByLabel("复测记录编号")).toHaveValue(evidence["复测记录编号"]);
      await review.getByLabel("复核理由").fill("已核对现场量具和复测记录");
      await review.getByRole("button", { name: "复核并关闭" }).click();
      await expect(managerPage.getByText("已关闭", { exact: true })).toBeVisible();
    } finally {
      await manager.close();
    }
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
