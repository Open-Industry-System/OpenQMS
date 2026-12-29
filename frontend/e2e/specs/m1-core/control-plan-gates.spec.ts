import { expect, test as base, type Page } from "../../fixtures/contrast";
import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { apiClient } from "../../helpers/api-client";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";
import { getSeedState } from "../../fixtures/seed-state";

const productLine = "DC-DC-100-E2E";
const cpApi = "/control-plans";
const revisionLabel = /发起修订|开启修订|创建修订草稿|start revision|create revision/i;

const items = [
  {
    step_no: "OP20", process_name: "密封圈装配", equipment: "到位检具",
    characteristic_no: "SC-20", product_characteristic: "密封圈装配到位", special_class: "SC",
    specification_tolerance: "整圈正确入槽", evaluation_method: "到位检具", sample_size: "1 件",
    sample_frequency: "逐件", control_method: "到位确认",
    reaction_plan: "暂停装配，通知班组长并隔离自上次合格确认以来的受影响产品", sort_order: 0,
  },
  {
    step_no: "OP20", process_name: "密封圈装配", equipment: "导向工装",
    characteristic_no: "PC-20", process_characteristic: "导向套定位间隙",
    specification_tolerance: "≤ 0.10 mm", evaluation_method: "塞规", sample_size: "1 次",
    sample_frequency: "换班及换工装后", control_method: "工装点检",
    reaction_plan: "停用工装，设备人员调整，质量复核合格后恢复", sort_order: 1,
  },
];

async function showLine(page: Page, line: string) {
  await page.addInitScript(code => {
    localStorage.setItem("openqms_locale", "zh-CN");
    localStorage.setItem("openqms_product_line", code);
  }, line);
}

const test = base.extend<{
  draft: {
    id: string;
    number: string;
    factory: string;
    writeData: (data: Record<string, unknown>) => Promise<void>;
  };
  openAsPlanner: (line: string, knownFactoryId?: string) => Promise<void>;
}>({
  // eslint-disable-next-line no-empty-pattern -- Playwright requires a destructured fixture argument.
  draft: async ({}, run) => {
    const manager = await seededSession("manager");
    const seed = await getSeedState();
    const line = seed.product_lines.find(p => p.code === productLine);
    const factory = seed.factories.find(f => f.id === line?.factory_id);
    if (!factory) throw new Error("浏览器测试缺少预期工厂与产品线");
    const number = `CP-GATE-${randomUUID().slice(0, 8)}`;
    const created = await manager.post(cpApi, {
      title: "PV-42 泵体装配", document_no: number, product_line_code: productLine, part_no: "PV-42",
    }, { validateStatus: code => code === 201 || code === 500 });
    let id: string | undefined = created.data.cp_id;
    if (created.status === 500) {
      // CP-01 covers the create response itself. Creation currently may commit
      // before response serialization fails. Recover only this unique fixture.
      const { data } = await manager.get(cpApi, { params: { product_line: productLine, page_size: 100 } });
      id = data.items.find((cp: { document_no: string }) => cp.document_no === number)?.cp_id;
    }
    if (!id) throw new Error(`测试草稿 ${number} 未保存（HTTP ${created.status}）`);
    const endpoint = `${cpApi}/${id}`;
    try {
      await run({
        id, number, factory: factory.name,
        writeData: async fields => {
          const saved = await manager.put(endpoint, fields, { validateStatus: code => code === 200 || code === 500 });
          if (saved.status === 500) {
            // A write can likewise persist before response serialization.
            // Verify the exact fixture data before exercising the next entry.
            const { data } = await manager.get(endpoint);
            for (const [key, value] of Object.entries(fields)) {
              if (key === "items" && Array.isArray(value)) {
                expect(data.items).toHaveLength(value.length);
                expect(data.items).toEqual(expect.arrayContaining(value.map(item => expect.objectContaining(item))));
              } else {
                expect(data[key], `测试草稿字段 ${key}`).toEqual(value);
              }
            }
          }
        },
      });
    } finally {
      // The E2E environment retains immutable snapshots and uses fresh fixture
      // numbers. Drafts without snapshots can use the normal delete endpoint.
      const { data: history } = await manager.get(endpoint + "/versions");
      if (history.total === 0) await manager.delete(endpoint);
    }
  },
  openAsPlanner: async ({ page }, run) => {
    const admin = await seededSession("admin");
    let userId: string | undefined;
    try {
      await run(async (line, knownFactoryId) => {
        const seed = await getSeedState();
        const factoryId = knownFactoryId ?? seed.product_lines.find(p => p.code === line)?.factory_id;
        if (!factoryId) throw new Error(`浏览器测试缺少产品线 ${line}`);
        const username = `cp-planner-${randomUUID().slice(0, 8)}`;
        const password = `CpTest9!${randomUUID()}`;
        const { data: user } = await admin.post("/auth/register", {
          username, password, display_name: "林艳", role_key: "planning_qe",
        });
        userId = user.user_id;
        await admin.patch(`/auth/users/${userId}`, {
          factory_ids: [factoryId], default_factory_id: factoryId,
        });
        await admin.post(`/admin/users/${userId}/product-lines`, { product_line_code: line });
        const { data: login } = await apiClient.post("/auth/login", { username, password });
        expect(login.user.permissions.planning).toBe(3);
        await page.addInitScript(session => {
          localStorage.setItem("access_token", session.token);
          if (session.refresh) localStorage.setItem("refresh_token", session.refresh);
          localStorage.setItem("current_factory_id", session.factoryId);
        }, { token: login.access_token, refresh: login.refresh_token, factoryId });
        await showLine(page, line);
      });
    } finally {
      // Account setup creates audit history, so retain the record as inactive.
      if (userId) await admin.patch(`/auth/users/${userId}`, { is_active: false });
    }
  },
});

test.use({ storageState: "e2e/.storage-state/manager.json" });

async function openDraft(page: Page, id: string, number: string) {
  await page.goto(`${cpApi}/${id}`);
  await expect(page.getByPlaceholder(/如 CP-|e\.g\. CP-/i)).toHaveValue(number);
}

const phases = [
  { phase: "sample", label: "样件" },
  { phase: "trial", label: "试生产" },
  { phase: "production", label: "生产" },
];

for (const { phase, label } of phases) {
  test(`CP-02 ${label}阶段在清单与编辑页面一致`, async ({ page, draft }) => {
    await draft.writeData({ phase });
    await showLine(page, productLine);
    await page.goto(cpApi);
    const row = page.getByRole("row").filter({ hasText: draft.number });
    await expect(row.getByRole("cell", { name: label, exact: true })).toBeVisible();
    await openDraft(page, draft.id, draft.number);
    await expect(page.locator(".ant-select-selection-item").filter({ hasText: new RegExp(`^${label}$`) })).toBeVisible();
  });
}

async function preparePlan(draft: { factory: string; writeData: (data: Record<string, unknown>) => Promise<void> }) {
  const manager = await seededSession("manager");
  const listing = (await manager.get("/fmea", {
    params: { fmea_type: "PFMEA", status: "approved", search: "PFMEA-E2E-DOCGATE-001" },
  })).data;
  const source = listing.items.find((doc: { document_no: string }) => doc.document_no === "PFMEA-E2E-DOCGATE-001");
  expect(source, "测试需要已批准的 PFMEA 种子").toBeDefined();
  await draft.writeData({
    phase: "production", part_name: "泵体", drawing_rev: "B", org_factory: draft.factory,
    core_group: "工艺、质量、生产", contact_info: "工艺质量组", items, fmea_ref_id: source.fmea_id,
  });
  return source.document_no as string;
}

test("CP-09 工程师送审后出现待评审版本", async ({ page, draft, openAsPlanner }) => {
  await preparePlan(draft);
  await openAsPlanner(productLine);
  await openDraft(page, draft.id, draft.number);
  await expect(page.getByRole("button", { name: /批准|Approve/i })).toBeHidden();
  const submit = page.getByRole("button", { name: /提交评审|提交审核|送审|Submit for review/i });
  await expect(submit, "具备编辑权限的工程师应有送审入口").toBeVisible();
  await submit.click();
  // Allow a product confirmation dialog if the editor opens one.
  const dialog = page.getByRole("dialog").or(page.locator(".ant-popconfirm"));
  if (await dialog.isVisible()) {
    await dialog.getByRole("button", { name: /确定|确认|提交|OK|Confirm/i }).click();
  }
  const manager = await seededSession("manager");
  await expect.poll(async () => (await manager.get(`${cpApi}/${draft.id}`)).data.status).toMatch(/^(in_review|review)$/);
  const history = (await manager.get(`${cpApi}/${draft.id}/versions`)).data;
  expect(history.items).toEqual(expect.arrayContaining([expect.objectContaining({ change_type: "submit" })]));
});

async function readPublishedDownload(page: Page) {
  const [download] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: /下载生效文件|download effective file/i }).click(),
  ]);
  return readFile(await download.path(), "utf8");
}

test("CP-10 修订与退回重提期间保留 V1，批准后才下载 V2", async ({ page, draft, openAsPlanner, browser, watchContrast, baseURL }) => {
  test.setTimeout(60_000);
  await preparePlan(draft);
  const manager = await seededSession("manager");
  const endpoint = `${cpApi}/${draft.id}`;
  const savedControlMethod = async () => (await manager.get(endpoint)).data.items
    .find((item: { characteristic_no: string }) => item.characteristic_no === "PC-20")?.control_method;
  await manager.post(`${endpoint}/submit`);
  const { data: v1 } = await manager.post(`${endpoint}/approve`);
  expect(v1).toMatchObject({ status: "approved", version: 1 });

  await openAsPlanner(productLine);
  await openDraft(page, draft.id, draft.number);
  const publishedV1 = await readPublishedDownload(page);
  expect(publishedV1).toContain(`${draft.number} V1`);
  expect(publishedV1).toContain("工装点检");
  await page.getByRole("button", { name: revisionLabel }).click();
  const revision = page.getByRole("dialog");
  const confirmRevision = revision.getByRole("button", { name: revisionLabel });
  await expect(confirmRevision).toBeDisabled();
  const revisionReason = "增加定位间隙的工装复核记录";
  await revision.getByRole("textbox", { name: /修订原因|reason for revision/i }).fill(revisionReason);
  await confirmRevision.click();
  await expect.poll(async () => (await manager.get(endpoint)).data).toMatchObject({
    status: "draft", version: 2, approved_at: v1.approved_at, approved_by: v1.approved_by,
  });

  const changedMethod = "工装点检并记录定位间隙";
  await page.locator('input[value="工装点检"]').fill(changedMethod);
  await page.getByRole("button", { name: /保\s*存|save/i }).click();
  await expect.poll(savedControlMethod).toBe(changedMethod);
  expect(await readPublishedDownload(page)).toBe(publishedV1);

  const submit = page.getByRole("button", { name: /提交评审|submit for review/i });
  await submit.click();
  await expect.poll(async () => (await manager.get(endpoint)).data.status).toBe("review");
  expect(await readPublishedDownload(page)).toBe(publishedV1);

  const managerContext = await browser.newContext({ baseURL, storageState: "e2e/.storage-state/manager.json" });
  try {
    const reviewPage = await watchContrast(await managerContext.newPage());
    await showLine(reviewPage, productLine);
    await openDraft(reviewPage, draft.id, draft.number);
    const returnLabel = /退回控制计划|return control plan/i;
    await reviewPage.getByRole("button", { name: returnLabel }).click();
    const returnDialog = reviewPage.getByRole("dialog");
    const confirmReturn = returnDialog.getByRole("button", { name: returnLabel });
    await expect(confirmReturn).toBeDisabled();
    const returnReason = "请明确按班次记录工装复核";
    await returnDialog.getByRole("textbox", { name: /退回原因|reason for return/i }).fill(returnReason);
    await confirmReturn.click();
    await expect.poll(async () => (await manager.get(endpoint)).data.status).toBe("draft");
    expect(await readPublishedDownload(reviewPage)).toBe(publishedV1);

    await openDraft(page, draft.id, draft.number);
    const historyLabel = /版本历史|version history/i;
    await page.getByRole("tab", { name: historyLabel }).click();
    const history = page.getByRole("tabpanel", { name: historyLabel });
    await history.getByRole("switch").click();
    await expect(history.getByText(returnReason, { exact: false })).toBeVisible();
    await expect(history.getByText(revisionReason, { exact: false })).toBeVisible();
    await page.getByRole("tab", { name: /控制计划编辑器|control plan editor/i }).click();

    const finalMethod = "每班进行工装点检并记录定位间隙";
    await page.locator(`input[value="${changedMethod}"]`).fill(finalMethod);
    await page.getByRole("button", { name: /保\s*存|save/i }).click();
    await expect.poll(savedControlMethod).toBe(finalMethod);
    await submit.click();
    await expect.poll(async () => (await manager.get(endpoint)).data.status).toBe("review");

    await openDraft(reviewPage, draft.id, draft.number);
    await reviewPage.getByRole("button", { name: /批准|approve/i }).click();
    await expect.poll(async () => (await manager.get(endpoint)).data).toMatchObject({ status: "approved", version: 2 });
    const publishedV2 = await readPublishedDownload(reviewPage);
    expect(publishedV2).toContain(`${draft.number} V2`);
    expect(publishedV2).toContain(finalMethod);

    const { data: retained } = await manager.get(`${endpoint}/versions/1/0`);
    expect(retained.items_snapshot).toEqual(expect.arrayContaining([
      expect.objectContaining({ characteristic_no: "PC-20", control_method: "工装点检" }),
    ]));
  } finally {
    await managerContext.close();
  }
});

test("CP-11 下载草稿结果后关闭页面，独立核对内容", async ({ page, draft }, info) => {
  const sourceNo = await preparePlan(draft);
  await showLine(page, productLine);
  await openDraft(page, draft.id, draft.number);
  const exportName = /导出|下载.*(文件|计划)|生成.*(文件|计划)|export|download/i;
  const trigger = page.getByRole("button", { name: exportName }).or(page.getByRole("link", { name: exportName })).first();
  await expect(trigger, "控制计划应有可下载独立文件的入口").toBeVisible();
  const [download] = await Promise.all([page.waitForEvent("download"), trigger.click()]);
  const report = info.outputPath(path.basename(download.suggestedFilename()));
  await download.saveAs(report);
  await info.attach("控制计划文件", { path: report });
  await page.close();
  execFileSync("python3", [
    "../backend/tests/control_plan/cp_report_gate.py", report,
    "--document-no", draft.number, "--factory", draft.factory, "--pfmea", `${sourceNo} V1`, "--status", "草稿",
  ]);
  const manager = await seededSession("manager");
  expect((await manager.get(`${cpApi}/${draft.id}`)).data.status).toBe("draft");
});

test("CP-14 从控制行关联同厂量具，保存并重开可追溯", async ({ page, draft }) => {
  const manager = await seededSession("manager");
  const { product_lines } = await getSeedState();
  const factoryId = product_lines.find(line => line.code === productLine)?.factory_id;
  if (!factoryId) throw new Error("浏览器测试缺少 CP-14 量具的工厂");
  const gaugeNo = `CP-GAUGE-${randomUUID().slice(0, 8)}`;
  const gaugeName = "导向套定位间隙塞规";
  const { data: gauge } = await manager.post("/gauges", {
    gauge_no: gaugeNo, name: gaugeName, measuring_range: "0–0.20 mm", resolution: 0.001,
  }, { params: { factory_id: factoryId } });

  try {
    await draft.writeData({ items: [items[1]] });
    await showLine(page, productLine);
    await openDraft(page, draft.id, draft.number);
    await page.getByRole("button", { name: "关联量测", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "量测关联", exact: true });
    await dialog.getByRole("combobox", { name: "量具", exact: true }).fill(gaugeNo);
    await page.getByText(`${gaugeNo} · ${gaugeName}`, { exact: true }).click();
    await expect(dialog.getByText(/保存后.*Gage R&R/)).toBeVisible();
    await dialog.getByRole("button", { name: "应用到控制行", exact: true }).click();

    const [saved] = await Promise.all([
      page.waitForResponse(response => new URL(response.url()).pathname === `/api${cpApi}/${draft.id}`
        && response.request().method() === "PUT"),
      page.getByRole("button", { name: /保\s*存/ }).click(),
    ]);
    expect(saved.status(), await saved.text()).toBe(200);
    const { data: reopened } = await manager.get(`${cpApi}/${draft.id}`);
    expect(reopened.items).toEqual([expect.objectContaining({
      characteristic_no: "PC-20", gauge_id: gauge.gauge_id,
    })]);

    await openDraft(page, draft.id, draft.number);
    await page.getByRole("button", { name: "查看量测关联", exact: true }).click();
    await expect(dialog.getByRole("link", { name: gaugeNo, exact: true })).toHaveAttribute("href", `/msa/gauges/${gauge.gauge_id}`);

    const deletion = await manager.delete(`/gauges/${gauge.gauge_id}`, { validateStatus: () => true });
    expect(deletion.status).toBe(400);
    const { data: preserved } = await manager.get(`${cpApi}/${draft.id}`);
    expect(preserved.items[0].gauge_id).toBe(gauge.gauge_id);
  } finally {
    await draft.writeData({ items: [{ ...items[1], gauge_id: null }] });
    await manager.delete(`/gauges/${gauge.gauge_id}`);
  }
});
