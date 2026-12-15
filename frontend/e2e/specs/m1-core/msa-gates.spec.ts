import { expect, test as base, type Page } from "../../fixtures/contrast";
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
    let retainedForReview = false;
    try {
      const { data } = await engineer.post("/msa/bias", {
        title, gauge_id: gauge.gauge_id, characteristic_name: "PC-20 导向套定位间隙", unit: "mm",
        reference_value: 0.050, sample_size: readings.length, product_line_code: productLine,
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
        const latest = await engineer.get(entity, { validateStatus: status => status === 200 || status === 404 });
        retainedForReview = ["review", "completed"].includes(latest.data.status);
        if (latest.status === 200 && !retainedForReview) await engineer.delete(entity);
      }
    } finally {
      if (!retainedForReview) {
        const path = `/gauges/${gauge.gauge_id}`;
        const remaining = await engineer.get(path, { validateStatus: status => status === 200 || status === 404 });
        if (remaining.status === 200) await engineer.delete(path);
      }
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

test("MSA-15 台账和研究首页可按编号搜索并再次刷新", async ({ page, study }) => {
  for (const [path, endpoint, keyword, failure] of [
    ["/msa/gauges", "/api/gauges", study.gaugeNo, "加载量具列表失败"],
    ["/msa/studies", "/api/msa/studies", study.number, "加载研究列表失败"],
  ]) {
    await page.goto(path);
    const main = page.getByRole("main");
    const input = main.getByRole("textbox").first();
    const search = main.getByRole("button", { name: /搜\s*索/ });
    for (const act of [() => input.fill(keyword), () => search.click(), () => input.press("Enter")]) {
      const [response] = await Promise.all([
        page.waitForResponse(r => {
          const url = new URL(r.url());
          return url.pathname === endpoint && url.searchParams.get("search") === keyword;
        }),
        act(),
      ]);
      expect(response.ok()).toBe(true);
      await expect(search).not.toHaveClass(/ant-btn-loading/);
      await expect(main.getByText(keyword, { exact: true })).toBeVisible();
    }
    await page.route(`**${endpoint}?*`, route => route.fulfill({ status: 500, json: {} }), { times: 1 });
    await input.fill(keyword + "-missing");
    await expect(main.getByRole("alert").filter({ hasText: failure })).toBeVisible();
    await expect(main.getByText(keyword, { exact: true })).toBeHidden();
    await input.fill(keyword);
    await expect(main.getByText(keyword, { exact: true })).toBeVisible();
    await expect(main.getByText(failure)).toBeHidden();
  }
});

test("MSA-15 量具编辑直达已填表单，取消后查看仍是原值", async ({ page, study }) => {
  const main = page.getByRole("main");
  const row = main.getByRole("row").filter({ hasText: study.gaugeNo });
  const number = main.getByRole("textbox", { name: "量具编号" });
  await page.goto("/msa/gauges");
  await main.getByRole("textbox").first().fill(study.gaugeNo);
  await row.getByRole("button", { name: /编\s*辑/ }).click();
  await expect(number).toHaveValue(study.gaugeNo);
  await number.fill("未保存的修改");
  await main.getByRole("button", { name: /取\s*消/ }).click();
  await expect(number).toBeHidden();
  await expect(main.getByText(study.gaugeNo, { exact: true })).toBeVisible();
  await main.getByRole("button", { name: /返\s*回/ }).click();
  await main.getByRole("textbox").first().fill(study.gaugeNo);
  await row.getByRole("button", { name: /查\s*看/ }).click();
  await expect(main.getByText(study.gaugeNo, { exact: true })).toBeVisible();
  await expect(number).toBeHidden();
});

test("MSA-01 已关联研究的量具删除失败，原记录保留且不显示数据库错误", async ({ page, study }) => {
  const engineer = await seededSession("engineer");
  const path = `/msa/bias/${study.id}`;
  const { data: original } = await engineer.get(path);
  await page.goto("/msa/gauges");
  const main = page.getByRole("main");
  await main.getByRole("textbox").first().fill(study.gaugeNo);
  const row = main.getByRole("row").filter({ hasText: study.gaugeNo });
  await row.getByRole("button", { name: /删\s*除/ }).click();
  const [response] = await Promise.all([
    page.waitForResponse(r => r.request().method() === "DELETE" &&
      new URL(r.url()).pathname === `/api/gauges/${original.gauge_id}`),
    page.locator(".ant-popconfirm:visible").getByRole("button", { name: /删\s*除/ }).click(),
  ]);
  expect(response.status()).toBe(400);
  await expect(page.getByText("量具仍有关联记录，无法删除", { exact: true })).toBeVisible();
  await expect(row.getByRole("button", { name: /删\s*除/ })).toBeEnabled();
  expect((await engineer.get(path)).data.gauge_id).toBe(original.gauge_id);
});

test("MSA-15 删除研究和量具先确认编号，取消零写入，确认仅删除一次", async ({ page, study }) => {
  const main = page.getByRole("main");
  const engineer = await seededSession("engineer");
  const { data: bias } = await engineer.get(`/msa/bias/${study.id}`);
  for (const [path, number, endpoint] of [
    ["/msa/studies", study.number, `/msa/bias/${study.id}`],
    ["/msa/gauges", study.gaugeNo, `/gauges/${bias.gauge_id}`],
  ]) {
    await page.goto(path);
    await main.getByRole("textbox").first().fill(number);
    const row = main.getByRole("row").filter({ hasText: number });
    const remove = row.getByRole("button", { name: /删\s*除/ });
    const popup = page.locator(".ant-popconfirm:visible");
    let deletes = 0;
    page.on("request", req => {
      if (req.method() === "DELETE" && new URL(req.url()).pathname === "/api" + endpoint) deletes++;
    });
    await remove.click();
    await expect(popup).toContainText(number);
    await popup.getByRole("button", { name: /取\s*消/ }).click();
    await expect(popup).toBeHidden();
    expect(deletes).toBe(0);
    expect((await engineer.get(endpoint)).status).toBe(200);
    await remove.click();
    const [response] = await Promise.all([
      page.waitForResponse(r => r.request().method() === "DELETE" && new URL(r.url()).pathname === "/api" + endpoint),
      popup.getByRole("button", { name: /删\s*除/ }).dblclick(),
    ]);
    expect(response.ok()).toBe(true);
    await expect(row).toBeHidden();
    expect(deletes).toBe(1);
    expect((await engineer.get(endpoint, { validateStatus: () => true })).status).toBe(404);
  }
});

test("MSA-08 工程师计算十次读数的偏倚并核对结果", async ({ page, study }) => {
  await compute(page, study);
  const engineer = await seededSession("engineer");
  const { data } = await engineer.get(`/msa/bias/${study.id}/result`);
  expect(data.mean).toBeCloseTo(0.055, 8);
  expect(data.bias).toBeCloseTo(0.005, 8);
  expect(data.lower_ci).toBeCloseTo(0.003153, 5);
  expect(data.upper_ci).toBeCloseTo(0.006847, 5);
});

test("MSA-12 工程师能提交研究，由质量负责人确认正式结论", async ({ page, study, browser, watchContrast, baseURL }) => {
  await compute(page, study);
  await expect.soft(page.getByRole("button", { name: accepts }), "工程师无确认通过权限").toBeHidden();
  await expect.soft(page.getByRole("button", { name: rejects }), "工程师无确认不通过权限").toBeHidden();
  await page.getByRole("button", { name: /提交复核|提交确认|提交审批|submit for review/i }).click();
  const engineer = await seededSession("engineer");
  const endpoint = `/msa/bias/${study.id}`;
  await expect.poll(async () => (await engineer.get(endpoint)).data.status).toBe("review");
  const forbidden = await engineer.post(`${endpoint}/complete`, null, { validateStatus: () => true });
  expect(forbidden.status).toBe(403);
  const managerContext = await browser.newContext({ baseURL, storageState: "e2e/.storage-state/manager.json" });
  try {
    const reviewPage = await watchContrast(await managerContext.newPage());
    await reviewPage.goto(`/msa/studies/bias/${study.id}`);
    await reviewPage.getByRole("tab", { name: /分析结果|results/i }).click();
    await expect(reviewPage.getByRole("button", { name: accepts })).toBeDisabled();
    const decline = reviewPage.getByRole("button", { name: /不\s*通过|\breject\b/i });
    await expect(decline).toBeVisible();
    await decline.click();
    await expect.poll(async () => (await engineer.get(endpoint)).data.status).toBe("completed");
    expect((await engineer.get(endpoint)).data.accepted_by).toBeNull();
    await page.goto("/msa/studies");
    const main = page.getByRole("main");
    await main.getByRole("textbox").first().fill(study.number);
    const row = main.getByRole("row").filter({ hasText: study.number });
    await expect(row).toBeVisible();
    await expect(row.getByRole("button", { name: /删\s*除/ })).toHaveCount(0);
  } finally {
    await managerContext.close();
  }
});

test("MSA-12 已计算的 GR&R 只允许质量负责人确认结论", async ({ page, browser, watchContrast, baseURL }) => {
  const engineer = await seededSession("engineer");
  const { data: charts } = await engineer.get("/spc/inspection-characteristics", {
    params: { product_line: productLine, page_size: 100 },
  });
  const chart = charts.items.find((item: { ic_code: string }) => item.ic_code === "SPC-D3-E2E-001");
  if (!chart) throw new Error("浏览器测试缺少 GR&R 的同线 SPC 种子特性");

  const title = `输出电压交叉 GR&R ${randomUUID().slice(0, 8)}`;
  const { data: grr } = await engineer.post("/msa/grr", {
    title, characteristic_name: chart.characteristic_name, spc_characteristic_id: chart.ic_id,
    unit: "V", tolerance_lower: chart.spec_lower, tolerance_upper: chart.spec_upper,
    appraiser_count: 3, part_count: 10, trial_count: 3,
  });
  const entity = `/msa/grr/${grr.study_id}`;
  const results = async (studyPage: Page) => {
    await studyPage.goto(`/msa/studies/grr/${grr.study_id}`);
    await expect(studyPage.getByRole("heading", { level: 1 }).filter({ hasText: title })).toBeVisible();
    await studyPage.getByRole("tab", { name: /分析结果|results/i }).click();
    const panel = studyPage.getByRole("tabpanel", { name: /分析结果|results/i });
    await expect(panel.getByText(/NDC/i)).toBeVisible();
    return panel;
  };
  const rejectDecision = /不通过|reject/i;

  try {
    const measurements = ["林艳", "周敏", "陈岚"].flatMap((appraiser, appraiserIndex) =>
      Array.from({ length: 10 }, (_, part) => [1, 2, 3].map(trial => ({
        appraiser_name: appraiser,
        part_no: `PV-${part + 1}`,
        trial_no: trial,
        value: (4750 + part * 50 + appraiserIndex + trial) / 1000,
      }))).flat(),
    );
    await engineer.post(`${entity}/measurements`, { measurements });
    const { data: result } = await engineer.post(`${entity}/compute`);
    expect(result.ndc).toBeGreaterThan(5);

    const engineerResults = await results(page);
    await expect(engineerResults.getByRole("button", { name: accepts })).toHaveCount(0);
    await expect(engineerResults.getByRole("button", { name: rejectDecision })).toHaveCount(0);
    for (const accepted of [true, false]) {
      const denied = await engineer.post(`${entity}/complete`, null, {
        params: { accepted }, validateStatus: () => true,
      });
      expect(denied.status, `工程师提交 accepted=${accepted} 应被阻止`).toBe(403);
    }
    expect((await engineer.get(entity)).data).toMatchObject({ status: "ongoing", accepted_by: null });

    const managerContext = await browser.newContext({ baseURL, storageState: "e2e/.storage-state/manager.json" });
    try {
      const managerResults = await results(await watchContrast(await managerContext.newPage()));
      await expect(managerResults.getByRole("button", { name: accepts })).toBeVisible();
      await expect(managerResults.getByRole("button", { name: rejectDecision })).toBeVisible();
    } finally {
      await managerContext.close();
    }
  } finally {
    await engineer.delete(entity);
  }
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
