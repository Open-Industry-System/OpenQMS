import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { existsSync } from "node:fs";
import { expect, test as base, type Page, type TestInfo } from "../../fixtures/contrast";
import { getSeedState } from "../../fixtures/seed-state";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";

const productLine = "DC-DC-100-E2E";
const seededSupplierNo = "D3-SUP-E2E-001";
const seededCapaNo = "8D-E2E-SCAR-001";
const responseText = "供应商确认模具定位销已更换，尚待三批后续验证";

type Supplier = { supplier_id: string; supplier_no: string; name: string };
type Scar = {
  scar_id: string; scar_no: string; description: string; status: string; capa_ref_id: string | null;
  source_id?: string; lot_numbers?: string[]; part_no?: string;
};
type Context = { supplier: Supplier; factoryId: string; admin: Awaited<ReturnType<typeof seededSession>> };
type Capa = { report_id: string; document_no: string; linked_scar: Scar | null };
const contactEmail = "scar-receiving@example.test";

function localMinute(timestamp: number) {
  const date = new Date(timestamp);
  return new Date(timestamp - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16).replace("T", " ");
}

function supplierReceipt(reference: string) {
  return {
    manufacturing_site: "苏州制造点", supplier_responder: "供应商质量员",
    received_at: new Date().toISOString(), channel: "邮件", source_message_id: reference, evidence_refs: [`${reference}.eml`],
  };
}

async function issueScar({ admin, factoryId, supplier }: Context, id: string) {
  const { data: actor } = await admin.get<{ user_id: string }>("/auth/me");
  const deadline = (days: number) => new Date(Date.now() + days * 86_400_000).toISOString();
  const { data } = await admin.post<Scar>(`/scars/${id}/transition`, {
    action: "issue", channel: "manual", delivery_reference: "E2E-HANDOVER-PROOF",
    handed_over_at: new Date(Date.now() - 120_000).toISOString(), owner_id: actor.user_id,
    recipient: { supplier_id: supplier.supplier_id, email: contactEmail },
    deadlines: { containment: deadline(1), corrective_plan: deadline(3), effectiveness: deadline(10) },
  }, { params: { factory_id: factoryId } });
  return data;
}

async function recordContainmentReceipt({ admin, factoryId }: Context, id: string) {
  const endpoint = `/scars/${id}/transition`;
  const scope = { params: { factory_id: factoryId } };
  await admin.post(endpoint, { action: "start" }, scope);
  await admin.post(endpoint, {
    action: "respond", stage: "containment", supplier_response: "收到遏制说明，实际处置凭证待核对。",
    ...supplierReceipt("E2E-CONTAINMENT-REPLY"),
  }, scope);
}

async function judgeLot(context: Context, part: string, lot: string, inspectionDate: string, judgment: "accepted" | "rejected") {
  const { admin, factoryId, supplier } = context;
  const scope = { params: { factory_id: factoryId } };
  const { data } = await admin.post<{ inspection_id: string; inspection_no: string }>("/iqc/inspections", {
    supplier_id: supplier.supplier_id, product_line_code: productLine, part_no: part,
    inspection_date: inspectionDate, lot_no: lot, lot_qty: 500, part_revision: "B",
  }, scope);
  const path = `/iqc/inspections/${data.inspection_id}`;
  await admin.post(`${path}/start`, {}, scope);
  await admin.post(`${path}/judge`, {
    inspection_result: judgment, sample_qty: 80, defect_qty: judgment === "rejected" ? 1 : 0,
  }, scope);
  return data;
}

async function issueSource(context: Context) {
  const { admin, factoryId, supplier } = context;
  const scope = { params: { factory_id: factoryId } };
  const tag = randomUUID().slice(0, 8);
  await admin.put(`/suppliers/${supplier.supplier_id}`, { contact_name: "E2E 供应商接收员", contact_email: contactEmail }, scope);
  const date = new Date(Date.now() - 86_400_000).toISOString().slice(0, 10);
  return judgeLot(context, `ISSUE-PART-${tag}`, `ISSUE-LOT-${tag}`, date, "rejected");
}

const test = base.extend<{ scarContext: Context; scar: Scar; issuedScar: Scar }>({
  scarContext: async ({ page }, use) => {
    const seed = await getSeedState();
    const line = seed.product_lines.find(item => item.code === productLine);
    if (!line) throw new Error("缺少 SCAR E2E 产品线");
    const admin = await seededSession("admin");
    const { data } = await admin.get<{ items: Supplier[] }>("/suppliers", {
      params: { factory_id: line.factory_id, search: seededSupplierNo },
    });
    const supplier = data.items.find(item => item.supplier_no === seededSupplierNo);
    if (!supplier) throw new Error("缺少 SCAR E2E 供应商");
    await page.addInitScript(({ factoryId, lineCode }) => {
      localStorage.setItem("openqms_locale", "zh-CN");
      localStorage.setItem("current_factory_id", factoryId);
      localStorage.setItem("openqms_product_line", lineCode);
    }, { factoryId: line.factory_id, lineCode: line.code });
    await use({ supplier, factoryId: line.factory_id, admin });
  },
  scar: async ({ scarContext }, use) => {
    const { supplier, factoryId, admin } = scarContext;
    const reference = `E2E-SCAR-${randomUUID().slice(0, 8)}`;
    const description = `${reference} L1120 密封圈外径超差`;
    const created = await admin.post<Scar>("/scars", {
      supplier_id: supplier.supplier_id,
      source_type: "manual",
      description,
      product_line_code: productLine,
      requested_action: "隔离受影响批次，提交根因与后续批次验证证据",
    }, { params: { factory_id: factoryId } });
    await use(created.data);
  },
  issuedScar: async ({ scarContext }, use) => {
    const source = await issueSource(scarContext);
    const { admin, factoryId, supplier } = scarContext;
    const scope = { params: { factory_id: factoryId } };
    const { data: draft } = await admin.post<Scar>("/scars", {
      supplier_id: supplier.supplier_id, source_type: "iqc", source_id: source.inspection_id,
      product_line_code: productLine, description: "来料拒收后按三个阶段跟踪",
      requested_action: "请隔离受影响批次并提交整改方案", manufacturing_site: "苏州制造点", part_revision: "B",
    }, scope);
    await use(await issueScar(scarContext, draft.scar_id));
  },
});

async function openScar(page: Page, scar: Scar) {
  await page.goto(`/scars/${scar.scar_id}`);
  const main = page.getByRole("main");
  await expect(main.getByRole("heading", { name: new RegExp(scar.scar_no), level: 1 })).toBeVisible();
  return main;
}

async function checkDownloadedReport(page: Page, scar: Scar, info: TestInfo, filename = "scar-evidence.xlsx") {
  const main = await openScar(page, scar);
  const control = main.getByRole("button", { name: "下载整改报告" });
  await expect(control).toBeVisible();
  const [download] = await Promise.all([page.waitForEvent("download"), control.click()]);
  const output = info.outputPath(filename);
  await download.saveAs(output);
  await info.attach(filename, { path: output });
  const venv = "../backend/.venv/bin/python";
  const python = process.env.E2E_REPORT_PYTHON ?? (existsSync(venv) ? venv : "python3");
  execFileSync(python, ["../backend/tests/scar_gates/scar_workbook_gate.py", output, "--scar", scar.scar_no]);
}

test.describe("SCAR 起草、验证和关联", () => {
  test.use({ storageState: "e2e/.storage-state/admin.json" });

  test("SCAR-01 列表能进入对应供应商和问题批次的详情", async ({ page, scar, scarContext }) => {
    await page.goto("/scars");
    const main = page.getByRole("main");
    await expect(main.getByRole("heading", { name: "SCAR 管理", level: 1 })).toBeVisible();
    const record = main.getByRole("row").filter({ hasText: scar.scar_no });
    await expect(record).toHaveCount(1);
    await expect(record.getByText(scarContext.supplier.name, { exact: true })).toBeVisible();
    await record.getByRole("button", { name: "查看" }).click();
    await expect(page).toHaveURL(new RegExp(`/scars/${scar.scar_id}$`));
    await expect(main.getByText(scar.description, { exact: true })).toBeVisible();
  });

  test("SCAR-03 新建时有草稿操作和正式发单依据", async ({ page, scarContext }) => {
    const source = await issueSource(scarContext);
    await page.goto("/scars");
    await page.getByRole("button", { name: "新建 SCAR" }).click();
    const editor = page.getByRole("dialog");
    await expect(editor).toBeVisible();
    const supplier = editor.getByRole("combobox", { name: "供应商" });
    await supplier.fill(seededSupplierNo);
    await page.getByTitle(new RegExp(seededSupplierNo)).first().click();
    await expect(editor.getByText(contactEmail, { exact: false })).toBeVisible();
    await editor.getByRole("combobox", { name: "正式来料拒收单" }).click();
    await page.getByTitle(new RegExp(source.inspection_no)).first().click();
    await editor.getByLabel("供应商制造地点").fill("苏州制造点");
    await editor.getByLabel("物料版本").fill("B");
    await editor.getByLabel("问题描述").fill("实际来料拒收，等待授权发单");
    await editor.getByLabel("要求措施").fill("隔离相关批次并提交整改证据");
    await editor.getByRole("button", { name: "保存草稿" }).click();
    await expect(page).toHaveURL(/\/scars\/[a-f0-9-]+$/);
    const main = page.getByRole("main");
    await expect(main.getByRole("heading", { name: /SCAR.*草稿/, level: 1 })).toBeVisible();
    await main.getByRole("button", { name: "登记人工发出" }).click();
    const send = page.getByRole("dialog", { name: "登记人工发出" });
    await send.getByRole("combobox", { name: "阶段负责人" }).click();
    await page.getByRole("option").first().click();
    const now = Date.now();
    for (const [label, time] of [
      ["实际人工转交时间", now - 60_000],
      ["遏制结果期限", now + 86_400_000],
      ["整改方案期限", now + 3 * 86_400_000],
      ["效果验证期限", now + 10 * 86_400_000],
    ] as const) {
      const picker = send.getByLabel(label);
      await picker.fill(localMinute(time));
      await picker.press("Enter");
    }
    await send.getByLabel("人工转交凭证编号").fill("E2E-SIGNED-HANDOVER");
    const [issued] = await Promise.all([
      page.waitForResponse(response => response.request().method() === "POST"
        && /\/api\/scars\/[^/]+\/transition$/.test(new URL(response.url()).pathname)),
      send.getByRole("button", { name: "确认发出" }).click(),
    ]);
    expect(issued.ok(), `正式发单返回 HTTP ${issued.status()}，${await issued.text()}`).toBe(true);
    await expect(send).toBeHidden();
    await expect(main.getByText("正式发单版本 1", { exact: true })).toBeVisible();
    await expect(main.getByText("E2E-SIGNED-HANDOVER", { exact: true })).toBeVisible();
  });

  test("SCAR-04 更正版保留原发出内容，迟到回执记在原版本", async ({ page, issuedScar }) => {
    const main = await openScar(page, issuedScar);
    await main.getByRole("button", { name: "批准内容更正" }).click();
    const change = page.getByRole("dialog", { name: "批准内容更正" });
    await change.getByLabel("问题描述").fill("来料拒收后补充首件核对要求");
    await change.getByLabel("更正原因").fill("确认当班首件记录缺失");
    await change.getByRole("button", { name: /确\s*[定认]/ }).click();
    await expect(main.getByText(/来料拒收后补充首件核对要求/).first()).toBeVisible();
    await main.getByRole("button", { name: "登记外发与接收凭证" }).click();
    const delivery = page.getByRole("dialog", { name: "登记外发与接收凭证" });
    await delivery.getByRole("combobox", { name: "发出版本" }).press("ArrowDown");
    await page.getByRole("option", { name: "正式发单版本 1", exact: true }).click();
    await delivery.getByRole("combobox", { name: "渠道结果" }).click();
    await page.getByText("已收回执", { exact: true }).click();
    await delivery.getByLabel("渠道凭证编号").fill("PV42-V1-LATE-ACK");
    const [acknowledged] = await Promise.all([
      page.waitForResponse(response => response.request().method() === "POST" && response.url().includes("/deliveries")),
      delivery.getByRole("button", { name: /确\s*[定认]/ }).click(),
    ]);
    expect(acknowledged.ok(), await acknowledged.text()).toBeTruthy();
    expect(await acknowledged.json()).toMatchObject({ version: 1, state: "received", reference: "PV42-V1-LATE-ACK" });
    await expect(main.getByText(/PV42-V1-LATE-ACK/)).toBeVisible();
  });

  test("SCAR-05 详情能看到三个阶段的截止时间", async ({ page, issuedScar }) => {
    const main = await openScar(page, issuedScar);
    await expect.soft(main.getByText(/遏制.*期限|遏制.*截止|containment deadline/i).first()).toBeVisible();
    await expect.soft(main.getByText(/整改方案.*期限|整改方案.*截止|action deadline/i).first()).toBeVisible();
    await expect(main.getByText(/验证.*期限|验证.*截止|verification deadline/i).first()).toBeVisible();
    await page.getByRole("menuitem", { name: /仪表盘/ }).click();
    const tasks = main.getByRole("region", { name: "我的任务", exact: true });
    await expect(tasks.getByRole("radio", { name: "待我处理" })).toBeChecked();
    const entry = tasks.getByRole("listitem").filter({ has: page.getByRole("link", { name: issuedScar.scar_no, exact: true }) });
    await expect(entry).toHaveCount(1);
    await expect(entry).toContainText("遏制结果期限");
    await entry.getByRole("link", { name: issuedScar.scar_no }).click();
    await expect(page).toHaveURL(new RegExp(`/scars/${issuedScar.scar_id}$`));
  });

  test("SCAR-06 从页面留存未知在途和处置缺项，补登后核对 IQC 回执", async ({ page, issuedScar: scar, scarContext }) => {
    const { admin, factoryId } = scarContext;
    const scope = { params: { factory_id: factoryId } };
    const lot = scar.lot_numbers?.[0];
    if (!lot || !scar.source_id) throw new Error("缺少正式发单的来料范围");
    const endpoint = `/scars/${scar.scar_id}/transition`;
    await admin.post(endpoint, { action: "start" }, scope);
    await admin.post(endpoint, {
      action: "respond", stage: "containment", supplier_response: "分选记录已提交，待核对在途数量及仓库回执。",
      manufacturing_site: "苏州制造点", supplier_responder: "E2E 供应商联系人", received_at: new Date().toISOString(),
      channel: "邮件", source_message_id: "CONTAINMENT-ORIGINAL", evidence_refs: ["CONTAINMENT-ORIGINAL.eml"],
    }, scope);
    const main = await openScar(page, scar);
    const openSupplement = () => main.getByRole("button", { name: "补登遏制记录" }).click();
    await openSupplement();
    const form = page.getByRole("dialog", { name: "补登遏制记录" });
    await expect(form.getByText(scar.source_id, { exact: true })).toBeVisible();
    await expect(form.getByLabel("原来料批次")).toHaveValue(lot);
    await form.getByRole("spinbutton", { name: "供应商库存" }).fill("0");
    await form.getByRole("spinbutton", { name: "接收工厂库存" }).fill("500");
    await form.getByRole("spinbutton", { name: "已用料" }).fill("0");
    const proof = [
      { label: "分选合规", type: "sort", quantity: 498, reference: "E2E-CONTAINMENT-SORT" },
      { label: "已报废", type: "scrap", quantity: 2, reference: "E2E-CONTAINMENT-SCRAP" },
    ];
    const choose = async (field: string, row: number, name: string) => {
      const select = form.getByRole("combobox", { name: field }).nth(row);
      await select.click();
      const list = await select.getAttribute("aria-controls");
      await page.locator(`[id="${list}"]`).getByRole("option", { name, exact: true }).click();
    };
    for (const [index, row] of proof.entries()) {
      await form.getByRole("button", { name: "添加处置记录" }).click();
      await choose("处置位置", index, "接收工厂库存");
      await choose("处置结果", index, row.label);
      await form.getByRole("spinbutton", { name: "处置数量" }).nth(index).fill(String(row.quantity));
      await form.getByLabel("处置凭证编号").nth(index).fill(row.reference);
    }
    const executedAt = new Date(Date.now() - 120_000);
    const localTime = new Date(executedAt.getTime() - executedAt.getTimezoneOffset() * 60_000);
    await form.getByLabel("实际执行时间").fill(localTime.toISOString().slice(0, 16).replace("T", " "));
    await form.getByLabel("实际执行时间").press("Enter");
    await form.getByLabel("实际执行责任人").fill("接收工厂仓库");
    await form.getByLabel("遏制证明引用").fill(proof.map(row => row.reference).join("\n"));
    const submit = async () => {
      const [saved] = await Promise.all([
        page.waitForResponse(response => response.request().method() === "POST"
          && new URL(response.url()).pathname === `/api${endpoint}`),
        form.getByRole("button", { name: /确\s*定|ok/i }).click(),
      ]);
      expect(saved.ok(), `补登遏制返回 HTTP ${saved.status()}，${await saved.text()}`).toBe(true);
    };
    await submit();
    await expect(form).toBeHidden();
    await expect(main.getByRole("alert").filter({ hasText: "在途数量待确认。" })).toBeVisible();
    await expect(main.getByRole("alert").filter({ hasText: "未找到批次、处置类别和数量一致的 IQC 成功回执。" })).toBeVisible();

    const iqcDispositions = `/iqc/inspections/${scar.source_id}/dispositions`;
    for (const { type, quantity, reference } of [...proof].reverse()) {
      const { data } = await admin.post<{ disposition_id: string }>(iqcDispositions, {
        type, lot_no: lot, quantity, reference, reason: "拒收批次分选处置",
      }, scope);
      await admin.post(`${iqcDispositions}/${data.disposition_id}/receipts`, {
        lot_no: lot, quantity, reference, event_id: `E2E-WAREHOUSE-${type}`, status: "succeeded",
      }, scope);
    }
    await openSupplement();
    await expect(form.getByLabel("原来料批次")).toHaveValue(lot);
    await expect(form.getByLabel("处置凭证编号").first()).toHaveValue(proof[0].reference);
    await expect(form.getByLabel("处置凭证编号").last()).toHaveValue(proof[1].reference);
    await form.getByRole("spinbutton", { name: "在途数量" }).fill("0");
    await submit();
    await expect(form).toBeHidden();
    await openScar(page, scar);
    await expect(main.getByText("遏制证据已核对", { exact: true })).toBeVisible();
    await expect(main.getByText(/E2E-WAREHOUSE-sort/)).toBeVisible();
    await expect(main.getByText(/E2E-WAREHOUSE-scrap/)).toBeVisible();
    await expect(main.getByText(new RegExp(`遏制版本 1.*${lot}`))).toBeVisible();
    await expect(main.getByText("CONTAINMENT-ORIGINAL", { exact: true })).toBeVisible();
  });

  test("SCAR-07 人工登记的回复来源和退回要求可重新打开核对", async ({ page, issuedScar: scar, scarContext }) => {
    await recordContainmentReceipt(scarContext, scar.scar_id);
    const main = await openScar(page, scar);
    await main.getByRole("button", { name: "提交回复", exact: true }).click();
    const reply = page.getByRole("dialog", { name: "提交供应商回复" });
    await reply.getByLabel("回复内容").fill("已全数分选，待补报废证明。");
    await reply.getByLabel("实际回复人").fill("供应商质量联系人王婧");
    await reply.getByLabel("供应商制造地点").fill("苏州制造点");
    await reply.getByLabel("收到时间").fill(localMinute(Date.now()));
    await reply.getByLabel("收到时间").press("Enter");
    await reply.getByLabel("回复渠道").fill("邮件");
    await reply.getByLabel("原件来源编号").fill("PV42-MAIL-1103");
    await reply.getByLabel("原件及附件引用").fill("PV42-MAIL-1103.eml\nPV42-L1120-sort.pdf");
    await reply.getByRole("button", { name: /确\s*定|ok/i }).click();
    await expect(reply).toBeHidden();
    await expect(main.getByText("回复版本 2", { exact: true })).toBeVisible();

    await main.getByRole("button", { name: /^退\s*回$/ }).click();
    const returned = page.getByRole("dialog", { name: "退回供应商回复" });
    await returned.getByLabel("需补充的内容").fill("补交同批次的报废证明。");
    await returned.getByLabel("补交期限").fill(localMinute(Date.now() + 86_400_000));
    await returned.getByLabel("补交期限").press("Enter");
    await returned.getByRole("combobox", { name: "补交负责人" }).click();
    await page.getByRole("option").first().click();
    await returned.getByRole("button", { name: /确\s*定|ok/i }).click();
    await expect(returned).toBeHidden();

    await page.getByRole("menuitem", { name: /SCAR 管理/ }).click();
    await expect(main.getByRole("heading", { name: "SCAR 管理", level: 1 })).toBeVisible();
    const reopened = main.getByRole("row").filter({ hasText: scar.scar_no });
    const [reloaded] = await Promise.all([
      page.waitForResponse(response => response.request().method() === "GET"
        && new URL(response.url()).pathname === `/api/scars/${scar.scar_id}`),
      reopened.getByRole("button", { name: "查看" }).click(),
    ]);
    expect(reloaded.ok(), `重新打开返回 HTTP ${reloaded.status()}`).toBe(true);
    await expect(main.getByRole("heading", { name: new RegExp(scar.scar_no), level: 1 })).toBeVisible();
    await expect(main.getByText("供应商质量联系人王婧", { exact: true })).toBeVisible();
    await expect(main.getByText("PV42-MAIL-1103", { exact: true })).toBeVisible();
    await expect(main.getByText(/PV42-L1120-sort\.pdf/)).toBeVisible();
    await expect(main.getByText("补交同批次的报废证明。", { exact: true })).toBeVisible();
  });

  test("SCAR-10 只有供应商文字回复时不能验证通过", async ({ page, issuedScar: scar, scarContext }) => {
    const { admin, factoryId } = scarContext;
    const endpoint = `/scars/${scar.scar_id}`;
    await recordContainmentReceipt(scarContext, scar.scar_id);
    await admin.post(`${endpoint}/transition`, {
      action: "respond", stage: "corrective_plan", replaces_reply_version: 1, supplier_response: responseText,
      ...supplierReceipt("E2E-UNVERIFIED-PLAN"),
    }, {
      params: { factory_id: factoryId },
    });
    const main = await openScar(page, scar);
    await expect(main.getByText(responseText, { exact: true })).toBeVisible();
    await expect(main.getByText("先批准验证计划，再提交批次证据", { exact: true })).toBeVisible();
    await expect(main.getByRole("button", { name: "复核批次证据" })).toHaveCount(0);
    const refused = await admin.post(`${endpoint}/transition`, { action: "verify", reply_version: 2 }, {
      params: { factory_id: factoryId }, validateStatus: () => true,
    });
    expect(refused.status).toBe(400);
    const { data } = await admin.get<Scar>(endpoint, { params: { factory_id: factoryId } });
    expect(data.status, "缺少验证批次与首件记录时不能变成已验证").not.toBe("verified");
  });

  test("SCAR-10 按已批准计划从真实来料判定记录复核后续批次", async ({ page, scarContext }) => {
    const { admin, factoryId, supplier } = scarContext;
    const scope = { params: { factory_id: factoryId } };
    const tag = randomUUID().slice(0, 8);
    const part = `PV42-${tag}`;
    const now = new Date();
    const today = now.toISOString().slice(0, 10);
    const yesterday = new Date(now.getTime() - 86_400_000).toISOString().slice(0, 10);

    async function judgeLot(lot: string, inspectionDate: string, judgment: "accepted" | "rejected") {
      const { data: inspection } = await admin.post<{ inspection_id: string; inspection_no: string }>("/iqc/inspections", {
        supplier_id: supplier.supplier_id, product_line_code: productLine, part_no: part,
        inspection_date: inspectionDate, lot_no: lot, lot_qty: 500, part_revision: "B",
      }, scope);
      const path = `/iqc/inspections/${inspection.inspection_id}`;
      const start = await admin.post(`${path}/start`, {}, { ...scope, validateStatus: () => true });
      expect(start.status, `开始来料检验 ${JSON.stringify(start.data)}`).toBe(200);
      await admin.post(`${path}/judge`, {
        inspection_result: judgment, sample_qty: 80, defect_qty: judgment === "rejected" ? 1 : 0,
      }, scope);
      return inspection;
    }

    await admin.put(`/suppliers/${supplier.supplier_id}`, { contact_name: "E2E 供应商接收员", contact_email: contactEmail }, scope);
    const original = await judgeLot(`REJECT-${tag}`, yesterday, "rejected");
    const sourceLink = `/iqc/inspections/${original.inspection_id}/trigger-scar`;
    const { data: linked } = await admin.post<{ linked_scar_id: string }>(sourceLink, {}, scope);
    const { data: retry } = await admin.post<{ linked_scar_id: string }>(sourceLink, {}, scope);
    expect(linked.linked_scar_id).toBeTruthy();
    expect(retry.linked_scar_id).toBe(linked.linked_scar_id);
    const endpoint = `/scars/${linked.linked_scar_id}`;
    const { data: draft } = await admin.get<Scar>(endpoint, scope);
    expect(draft.status).toBe("draft");
    await admin.put(endpoint, { manufacturing_site: "苏州制造点", requested_action: "确认根因与后续批次验证" }, scope);
    await issueScar(scarContext, draft.scar_id);
    await recordContainmentReceipt(scarContext, draft.scar_id);
    await admin.post(`${endpoint}/transition`, {
      action: "respond", stage: "corrective_plan", replaces_reply_version: 1, supplier_response: responseText,
      ...supplierReceipt("E2E-CORRECTIVE-PLAN"),
    }, scope);
    await admin.post(`${endpoint}/transition`, {
      action: "approve_verification_plan", reply_version: 2,
      verification_plan: {
        start_on: today, end_on: today, manufacturing_site: "苏州制造点", part_no: part,
        part_revision: "B", distinct_lot_count: 1, samples_per_lot: 80,
        max_out_of_spec_per_lot: 0, requires_first_article: false,
      },
    }, scope);
    const followup = await judgeLot(`FOLLOWUP-${tag}`, today, "accepted");
    await admin.post(`${endpoint}/transition`, {
      action: "record_effectiveness_submission", reply_version: 2, supplier_response: "已送交后续批次的实际检验结果。",
      ...supplierReceipt("E2E-VERIFICATION-REPLY"),
    }, scope);

    const { data: record } = await admin.get<Scar>(endpoint, scope);
    const main = await openScar(page, record);
    await expect(main.getByText("计划版本 1 · 回复版本 2", { exact: true })).toBeVisible();
    await main.getByRole("button", { name: "复核批次证据" }).click();
    const verification = page.getByRole("dialog", { name: "复核批次证据" });
    await verification.getByRole("combobox", { name: "后续批次 1" }).click();
    await page.getByRole("option", { name: new RegExp(followup.inspection_no) }).click();
    await verification.getByLabel("供应商制造地点").fill("苏州制造点");
    await verification.getByLabel("物料版本").fill("B");
    await verification.getByLabel("批次追溯记录编号").fill(`TRACK-${tag}`);
    await verification.getByRole("button", { name: /确\s*定|ok/i }).click();
    await expect(verification).toBeHidden();
    await expect(main.getByText("效果验证通过 · 计划 1 / 回复 2", { exact: true })).toBeVisible();
    await expect(main.getByRole("link", { name: followup.inspection_no })).toBeVisible();
    await expect(main.getByText("80 / 0", { exact: true })).toBeVisible();
    const { data } = await admin.get<Scar>(endpoint, scope);
    expect(data.status).toBe("verified");
  });

  test("SCAR-14 8D 和 SCAR 可双向查看对应单据", async ({ page, scarContext }) => {
    const { admin, factoryId, supplier } = scarContext;
    const scope = { factory_id: factoryId, product_line: productLine };
    const { data } = await admin.get<{ items: Capa[] }>("/capa", { params: { ...scope, page_size: 100 } });
    const seeded = data.items.find(capa => capa.document_no === seededCapaNo);
    if (!seeded) throw new Error("缺少 SCAR 联动的预置 8D");
    const { data: capa } = await admin.get<Capa>(`/capa/${seeded.report_id}`, { params: scope });
    const scar = capa.linked_scar ?? (await admin.post<Scar>(`/capa/${capa.report_id}/trigger-scar`, {
      supplier_id: supplier.supplier_id,
    }, { params: scope })).data;

    await page.goto(`/capa/${capa.report_id}`);
    await expect(page.locator('[data-e2e="capa-linked-scar"]')).toContainText(scar.scar_no);
    const main = await openScar(page, scar);
    await expect(main.getByText(seededCapaNo, { exact: true })).toBeVisible();
    await main.getByRole("button", { name: "查看", exact: true }).click();
    await expect(page).toHaveURL(new RegExp(`/capa/${capa.report_id}$`));
  });

  test("SCAR-16 从正式单据下载可独立复核的整改报告", async ({ page, issuedScar: scar }, info) => {
    await checkDownloadedReport(page, scar, info);
  });

  test("SCAR-16 页面复核并签核后下载已关闭的正式报告", async ({ page, issuedScar: scar, scarContext }, info) => {
    const { factoryId, admin } = scarContext;
    const lot = scar.lot_numbers?.[0];
    if (!lot || !scar.source_id || !scar.part_no) throw new Error("缺少正式发单的来料范围");
    const params = { factory_id: factoryId };
    const endpoint = `/scars/${scar.scar_id}/transition`;
    const post = (fields: object) => admin.post(endpoint, fields, { params });
    const today = new Date().toISOString().slice(0, 10);
    await post({ action: "start" });
    const dispositionPath = `/iqc/inspections/${scar.source_id}/dispositions`;
    const rows = [
      { type: "scrap", result: "scrapped", quantity: 2, reference: "SCAR-16-SCRAP" },
      { type: "sort", result: "conforming", quantity: 498, reference: "SCAR-16-SORT" },
    ];
    for (const { type, quantity, reference } of rows) {
      const { data } = await admin.post<{ disposition_id: string }>(dispositionPath, {
        type, lot_no: lot, quantity, reference, reason: "拒收批次分选处置",
      }, { params });
      await admin.post(`${dispositionPath}/${data.disposition_id}/receipts`, {
        lot_no: lot, quantity, reference, event_id: `SCAR-16-WAREHOUSE-${type}`, status: "succeeded",
      }, { params });
    }
    const emailReceipt = (reference: string) => ({
      manufacturing_site: "苏州制造点", received_at: new Date().toISOString(),
      supplier_responder: "供应商质量员", channel: "邮件", source_message_id: reference, evidence_refs: [`${reference}.eml`],
    });
    await post({
      action: "respond", stage: "containment", ...emailReceipt("SCAR-16-CONTAINMENT"), supplier_response: "原来料已分选处置",
      containment: {
        source_inspection_id: scar.source_id, lot_no: lot,
        affected_positions: { supplier_stock: 0, in_transit: 0, receiving_stock: 500, already_used: 0 },
        dispositions: rows.map(({ result, quantity, reference }) => ({ result, quantity, reference })),
        evidence_refs: rows.map(row => row.reference), executed_at: new Date().toISOString(), responsible_person: "接收工厂仓库",
      },
    });
    await post({
      action: "respond", stage: "corrective_plan", replaces_reply_version: 1, ...emailReceipt("SCAR-16-CORRECTION"),
      supplier_response: "已更换定位销并落实换模首件检查",
    });
    const main = await openScar(page, scar);
    await main.getByRole("button", { name: "复核根因与实施证据" }).click();
    const review = page.getByRole("dialog", { name: "复核根因与实施证据" });
    const confirm = async (dialog: typeof review) => {
      const [response] = await Promise.all([
        page.waitForResponse(item => item.request().method() === "POST" && new URL(item.url()).pathname === `/api${endpoint}`),
        dialog.getByRole("button", { name: /确\s*定|ok/i }).click(),
      ]);
      expect(response.ok(), `登记返回 HTTP ${response.status()}，${await response.text()}`).toBe(true);
    };
    const choose = async (field: string, index: number, option?: string) => {
      const select = review.getByRole("combobox", { name: field }).nth(index);
      await select.click();
      const list = await select.getAttribute("aria-controls");
      const options = page.locator(`[id="${list}"]`).getByRole("option", option ? { name: option, exact: true } : undefined);
      await options.first().click();
    };
    for (const [index, cause] of ["定位销磨损", "换模首件漏做"].entries()) {
      await review.getByLabel("原因说明").nth(index).fill(cause);
      await review.getByLabel("根因证据引用").nth(index).fill(`CAUSE-${index}`);
      await review.getByLabel("已实施措施说明").nth(index).fill(["更换定位销", "增加首件检查"][index]);
      await choose("措施负责人", index);
      const date = review.getByLabel("实际完成日期").nth(index);
      await date.fill(today);
      await date.press("Enter");
      await review.getByLabel("实施证据引用").nth(index).fill(`IMPLEMENTED-${index}`);
      await choose("文件处置决定", index, "已核对批准修订");
      await review.getByLabel("文件编号或评估凭证").nth(index).fill(`CONTROL-${index}`);
      await review.getByLabel("批准版本").nth(index).fill("C");
      await review.getByLabel("原文件批准凭证").nth(index).fill(`SUPPLIER-APPROVAL-${index}`);
    }
    await review.getByLabel("相似范围及评估依据").fill("复核同型模具的共用定位结构与首件工序");
    await confirm(review);
    await expect(review).toBeHidden();
    await expect(main.getByText(/IMPLEMENTED-0/)).toBeVisible();

    await post({ action: "approve_verification_plan", reply_version: 2, verification_plan: {
      start_on: today, end_on: today, manufacturing_site: "苏州制造点", part_no: scar.part_no,
      part_revision: "B", distinct_lot_count: 3, samples_per_lot: 80, max_out_of_spec_per_lot: 0, requires_first_article: false,
    } });
    const followups = [];
    for (const index of [1, 2, 3]) {
      const result = await judgeLot(scarContext, scar.part_no, `${lot}-V${index}`, today, "accepted");
      followups.push({ inspection_id: result.inspection_id, manufacturing_site: "苏州制造点",
        part_revision: "B", traceability_reference: `SCAR-16-TRACK-${index}` });
    }
    await post({ action: "record_effectiveness_submission", reply_version: 2, ...emailReceipt("SCAR-16-VERIFICATION"),
      supplier_response: "三批验证结果已提交" });
    await post({ action: "verify", reply_version: 2, verification_plan_version: 1, verification_batches: followups });
    await openScar(page, scar);
    await main.getByRole("button", { name: /^关\s*闭$/ }).click();
    const closing = page.getByRole("dialog", { name: "关闭 SCAR" });
    await closing.getByPlaceholder("请输入解决摘要").fill("三批验证通过");
    await closing.getByLabel("后续监视安排").fill("连续四周复查换模首件记录");
    await confirm(closing);
    await expect(closing).toBeHidden();
    await expect(main.getByText("关闭签核人", { exact: true })).toBeVisible();
    await checkDownloadedReport(page, scar, info);
    await main.getByRole("button", { name: "重新打开" }).click();
    const reopening = page.getByRole("dialog", { name: "重开正式整改" });
    await reopening.getByLabel("重开原因").fill("重新核对验证覆盖范围");
    await confirm(reopening);
    await expect(reopening).toBeHidden();
    await expect(main.getByText("历史关闭版本 1", { exact: true })).toBeVisible();
    await expect(main.getByText(/历史效果验证通过/)).toBeVisible();
    await checkDownloadedReport(page, scar, info, "scar-reopened.xlsx");
  });
});

test.describe("SCAR 只读视角", () => {
  test.use({ storageState: "e2e/.storage-state/viewer.json" });

  test("SCAR-17 只读账号可读授权单据且没有写入操作", async ({ page, scar }) => {
    await page.goto("/scars");
    const list = page.getByRole("main");
    await expect(list.getByRole("row").filter({ hasText: scar.scar_no })).toBeVisible();
    await expect.soft(list.getByRole("button", { name: "新建 SCAR" })).toHaveCount(0);
    const main = await openScar(page, scar);
    await expect(main.getByText(scar.description, { exact: true })).toBeVisible();
    await expect(main.getByRole("button", {
      name: /开始处理|发出 SCAR|登记人工发出|编辑草稿|提交回复|验证通过|关\s*闭|退\s*回|创建关联 8D/,
    })).toHaveCount(0);
  });
});
