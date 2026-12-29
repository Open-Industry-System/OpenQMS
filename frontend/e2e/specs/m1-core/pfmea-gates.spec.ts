import { expect, test as base, type Page } from "../../fixtures/contrast";
import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import path from "node:path";
import type { GraphData } from "../../../src/types";
import { getSeedState } from "../../fixtures/seed-state";
import { dfmeaSession as fmeaSession } from "../../helpers/dfmea-session";

const fixtureDir = path.resolve("../backend/tests/fmea");
const productLine = "DC-DC-100-E2E";
type Session = Awaited<ReturnType<typeof fmeaSession>>;

function pumpGraph(): GraphData {
  return JSON.parse(readFileSync(path.join(fixtureDir, "fixtures/pfmea-pump.json"), "utf8"));
}

function bandGraph(): GraphData {
  const graph = pumpGraph();
  const mainChain = new Set(["mode", "effect", "cause-a", "pc-a", "dc-a"]);
  const riskTypes = new Set(["FailureMode", "FailureEffect", "FailureCause", "PreventionControl", "DetectionControl", "RecommendedAction"]);
  const riskIds = new Set(graph.nodes.filter(n => riskTypes.has(n.type)).map(n => n.id));
  const nodes = graph.nodes.filter(n => !riskIds.has(n.id));
  const edges = graph.edges.filter(e => !riskIds.has(e.source) && !riskIds.has(e.target));
  for (const [s, o, d] of [[7, 5, 2], [9, 8, 1], [3, 8, 3], [5, 5, 3]]) {
    const suffix = `-${s}-${o}-${d}`;
    for (const n of graph.nodes.filter(n => mainChain.has(n.id))) {
      const clone = { ...n, id: n.id + suffix, name: n.name + suffix, ap: undefined };
      if (n.id === "effect") {
        Object.assign(clone, { severity: s, severity_plant: 1, severity_customer: s, severity_user: 1 });
      }
      if (n.id === "cause-a") {
        Object.assign(clone, {
          occurrence: o, risk_acceptance_reason: "PV-021 验证现有控制",
          control_sufficiency_reason: "极限工况验证 PV-021",
          management_review_evidence: "主管复核 PV-021",
        });
      }
      if (n.id === "dc-a") clone.detection = d;
      nodes.push(clone);
    }
    for (const e of graph.edges.filter(e => mainChain.has(e.target) && (e.source === "op20-function" || mainChain.has(e.source)))) {
      edges.push({ ...e, source: mainChain.has(e.source) ? e.source + suffix : e.source, target: e.target + suffix });
    }
  }
  return { ...graph, nodes, edges };
}

const test = base.extend<{
  pump: { engineer: Session; manager: Session; id: string; endpoint: string; number: string };
}>({
  pump: async ({ page }, run) => {
    const engineer = await fmeaSession("engineer");
    const manager = await fmeaSession("manager");
    const number = `PF-GATE-${randomUUID().slice(0, 8)}`;
    const { data } = await engineer.post("/fmea", {
      document_no: number, title: "PV-42 泵体装配", fmea_type: "PFMEA", product_line_code: productLine,
    });
    const id: string = data.fmea_id;
    try {
      await page.addInitScript(code => {
        localStorage.setItem("openqms_locale", "zh-CN");
        localStorage.setItem("openqms_product_line", code);
      }, productLine);
      await run({ engineer, manager, id, endpoint: `/fmea/${id}`, number });
    } finally {
      const admin = await fmeaSession("admin");
      await admin.post("/e2e/cleanup", null, { params: { prefix: number } });
    }
  },
});

test.use({ storageState: "e2e/.storage-state/engineer.json" });

test("PF-01 工程师新建未完成草稿并可从列表继续编制", async ({ page }) => {
  const engineer = await fmeaSession("engineer");
  const number = `PF-GATE-${randomUUID().slice(0, 8)}`;
  const title = "泵体装配过程草稿";
  const selectedProductLine = "DC-DC-100";
  await page.addInitScript(code => {
    localStorage.setItem("openqms_locale", "zh-CN");
    localStorage.setItem("openqms_product_line", code);
  }, selectedProductLine);

  try {
    await page.goto("/fmea");
    await page.locator('[data-e2e="fmea-create"]').click();
    const dialog = page.getByRole("dialog");
    await dialog.getByLabel(/文档编号|Document No\./i).fill(number);
    await dialog.getByLabel(/标题|title/i).fill(title);
    const [created] = await Promise.all([
      page.waitForResponse(response => response.request().method() === "POST"
        && new URL(response.url()).pathname === "/api/fmea"),
      dialog.getByRole("button", { name: /^(创建|确\s*定|Create|OK)$/i }).click(),
    ]);
    expect(created.ok()).toBe(true);
    const draft = await created.json() as { fmea_id: string };
    const editorPath = `/fmea/pfmea-wizard/${draft.fmea_id}`;
    await expect(page).toHaveURL(editorPath);

    const stored = (await engineer.get(`/fmea/${draft.fmea_id}`)).data;
    expect(stored).toMatchObject({
      document_no: number, title, fmea_type: "PFMEA", status: "draft", product_line_code: selectedProductLine,
    });
    expect((await engineer.get(`/fmea/${draft.fmea_id}/versions`)).data.total).toBe(0);

    await page.goto("/fmea");
    const row = page.locator(`[data-e2e="row-${number}"]`);
    await expect(row.getByText(title, { exact: true })).toBeVisible();
    await row.locator('[data-e2e="fmea-open"]').click();
    await expect(page).toHaveURL(editorPath);
    await expect(page.locator('[data-e2e="fmea-recommend"]').first()).toBeVisible();
  } finally {
    const admin = await fmeaSession("admin");
    await admin.post("/e2e/cleanup", null, { params: { prefix: number } });
  }
});

async function openResult(page: Page, id: string, number: string) {
  await page.goto(`/fmea/pfmea-wizard/${id}`);
  await expect(page.getByRole("heading").filter({ hasText: number })).toBeVisible();
  await page.getByRole("button", { name: /结果文档|结果文件化|Result Documentation|Results/i }).click();
  await expect(page.getByRole("button", { name: /完成创建|Finish/i })).toBeVisible();
}

test.describe("手机视口", () => {
  test.use({ viewport: { width: 390, height: 700 }, isMobile: true, hasTouch: true });

  test("PF-01 窄屏可阅读并移动向导步骤", async ({ page, pump }) => {
    await page.goto(`/fmea/pfmea-wizard/${pump.id}`);
    await expect(page.getByRole("heading").filter({ hasText: pump.number })).toBeVisible();
    const steps = page.getByRole("combobox", { name: "步骤", exact: true });
    await expect(steps).toBeVisible();
    await expect(steps).toHaveValue("0");
    await expect(steps.locator('option[value="6"]')).toBeDisabled();
    await page.getByRole("button", { name: "下一步", exact: true }).click();
    await expect(steps).toHaveValue("1");
    await steps.selectOption("0");
    await expect(steps).toHaveValue("0");
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
    expect((await pump.engineer.get(pump.endpoint)).data.status).toBe("draft");
  });
});

async function submit(page: Page, name: RegExp) {
  await page.getByRole("button", { name }).click();
  await page.locator(".ant-popconfirm").getByRole("button", { name: /^确\s*[认定]$|^OK$|^Yes$/i }).click();
}

test("PF-02 完成七步仍是草稿，再提交才进入待评审", async ({ page, pump }) => {
  const graph = pumpGraph();
  graph.wizardScope!.wizard_completed = false;
  await pump.engineer.put(pump.endpoint, { graph_data: graph });
  await openResult(page, pump.id, pump.number);
  await page.getByRole("button", { name: /完成创建|Finish/i }).click();
  await page.waitForURL(`**${pump.endpoint}`);
  const completed = (await pump.engineer.get(pump.endpoint)).data;
  expect(completed.status).toBe("draft");
  expect(completed.graph_data.wizardScope.wizard_completed).toBe(true);
  expect((await pump.engineer.get(pump.endpoint + "/versions")).data.total).toBe(0);

  await submit(page, /提交审核|提交评审|Submit for Review/i);
  await expect.poll(async () => (await pump.engineer.get(pump.endpoint)).data.status).toBe("in_review");
  const submitted = (await pump.manager.get(pump.endpoint + "/versions")).data;
  expect(submitted.items).toHaveLength(1);
  expect(submitted.items[0]).toMatchObject({ change_type: "submit", created_by: completed.created_by });
});

for (const example of ["pump", "no-bands"] as const) {
  test(example === "pump" ? "PF-10 下载实际结果文件并按失效链核对" : "PF-18 未配置分档，结果保留乘积和 AP", async ({ page, pump }, info) => {
    await pump.engineer.put(pump.endpoint, { graph_data: example === "pump" ? pumpGraph() : bandGraph() });
    await openResult(page, pump.id, pump.number);
    const name = /生成.*(文件|报告)|导出|下载.*(文件|报告)|export|download|generate.*report/i;
    const generate = page.getByRole("button", { name }).or(page.getByRole("link", { name })).first();
    await expect(generate, "PFMEA 第七步应提供结构化结果文件的生成入口").toBeVisible();
    const [download] = await Promise.all([page.waitForEvent("download"), generate.click()]);
    const file = info.outputPath(path.basename(download.suggestedFilename()));
    await download.saveAs(file);
    await info.attach("PFMEA result", { path: file });
    await page.close();
    expect((await pump.engineer.get(pump.endpoint)).data.status).toBe("draft");
    const seed = await getSeedState();
    const line = seed.product_lines.find(item => item.code === productLine);
    const factory = seed.factories.find(item => item.id === line?.factory_id);
    expect(line, "E2E 产品线种子").toBeDefined();
    expect(factory, "E2E 工厂种子").toBeDefined();
    execFileSync("python3", [
      path.join(fixtureDir, "pfmea_report_gate.py"), example, file, "--document-no", pump.number,
      "--factory", factory!.name, "--product-line", line!.name,
    ]);
  });
}

for (const initial of ["draft", "rework"] as const) {
  test(`PF-11 ${initial === "draft" ? "首次送审" : "退回重提"}检查当前工序的失效影响`, async ({ page, pump }) => {
    const graph = pumpGraph();
    await pump.engineer.put(pump.endpoint, { graph_data: graph });
    if (initial === "rework") {
      await pump.engineer.post(pump.endpoint + "/transition", { target_status: "in_review" });
      await pump.manager.post(pump.endpoint + "/transition", { target_status: "rework", reason: "复核 OP20 影响" });
    }
    graph.nodes = graph.nodes.filter(n => n.id !== "effect");
    graph.edges = graph.edges.filter(e => e.source !== "effect" && e.target !== "effect");
    await pump.engineer.put(pump.endpoint, { graph_data: graph });
    const before = (await pump.engineer.get(pump.endpoint + "/versions")).data;
    await page.goto(pump.endpoint);
    await submit(page, initial === "draft" ? /提交审核|提交评审|Submit for Review/i : /重新提交|Resubmit/i);

    await expect.soft(page.getByText(/OP20.*(缺少|缺失).*影响|(影响|后果).*(缺少|缺失)|missing.*effect/i).first(),
      "应定位 OP20 缺少失效影响").toBeVisible();
    expect.soft((await pump.engineer.get(pump.endpoint)).data.status).toBe(initial);
    expect.soft((await pump.engineer.get(pump.endpoint + "/versions")).data.total).toBe(before.total);
    const queue = await pump.manager.get("/fmea", { params: { search: pump.number, status: "in_review" } });
    expect(queue.data.total).toBe(0);
  });
}

test("PF-17 工程师从 V1 自行开启修订草稿，V1 继续可查", async ({ page, pump }) => {
  await pump.engineer.put(pump.endpoint, { graph_data: pumpGraph() });
  await pump.engineer.post(pump.endpoint + "/transition", { target_status: "in_review" });
  await pump.manager.post(pump.endpoint + "/transition", { target_status: "approved" });
  const approved = (await pump.engineer.get(pump.endpoint + "/versions")).data;
  const v1 = approved.items.find((item: { change_type: string }) => item.change_type === "approve");
  expect(v1).toBeDefined();
  const snapshotUrl = `${pump.endpoint}/versions/${v1.major_no}/${v1.minor_no}`;
  const original = (await pump.engineer.get(snapshotUrl)).data;

  await page.goto(pump.endpoint);
  await expect(page.getByText(pump.number, { exact: true })).toBeVisible();
  const revise = page.getByRole("button", { name: /发起修订|开启修订|创建修订草稿|start revision|create revision/i });
  await expect(revise, "有编辑权的工程师应能从已批准版本开启修订草稿").toBeVisible();
  await revise.click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  await dialog.getByRole("textbox").fill("OP20 更换装配工装并新增到位检测");
  await dialog.getByRole("button", { name: /^(确定|确认|创建草稿|confirm|create draft)$/i }).click();
  await expect(page.getByText(/修订草稿|Revision draft/i).first()).toBeVisible();
  await page.reload();
  await expect(page.getByText(/修订草稿|Revision draft/i).first()).toBeVisible();

  expect((await pump.engineer.get(snapshotUrl)).data).toEqual(original);
  const queue = await pump.manager.get("/fmea", { params: { search: pump.number, status: "in_review" } });
  expect(queue.data.total).toBe(0);
  const history = (await pump.engineer.get(pump.endpoint + "/versions")).data;
  expect(history.items.filter((item: { change_type: string }) => item.change_type === "approve")).toEqual([v1]);
});
