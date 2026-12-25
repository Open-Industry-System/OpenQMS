import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import { expect, test as base, type Page, type TestInfo } from "../../fixtures/contrast";
import { getSeedState } from "../../fixtures/seed-state";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";

const lineCode = "DC-DC-100-E2E";
const customerCode = "CQ-PV42-E2E";
const batch = "PV42-P1102";

type Customer = { customer_id: string; customer_code: string };
type Complaint = { complaint_id: string; complaint_no: string; status: string };
type Rma = { rma_id: string; rma_no: string; status: string; complaint_id: string | null };
type Context = {
  admin: Awaited<ReturnType<typeof seededSession>>;
  factoryId: string;
  customerId: string;
  openComplaint: Complaint;
  respondedComplaint: Complaint;
  closedComplaint: Complaint;
  openRma: Rma;
  pendingRma: Rma;
  readyToCloseRma: Rma | undefined;
  closedRma: Rma;
};

const test = base.extend<{ cq: Context }>({
  cq: async ({ page }, provideContext) => {
    const seed = await getSeedState();
    const line = seed.product_lines.find(item => item.code === lineCode);
    if (!line) throw new Error("缺少客诉与 RMA 验收产品线");
    const admin = await seededSession("admin");
    const { data: customers } = await admin.get<{ items: Customer[] }>("/customers", {
      params: { factory_id: line.factory_id, q: customerCode },
    });
    const customer = customers.items.find(item => item.customer_code === customerCode);
    if (!customer) throw new Error("请先在独立浏览器数据库运行客诉与 RMA 验收数据脚本");
    const params = { factory_id: line.factory_id, customer_id: customer.customer_id, product_line: lineCode };
    const [{ data: complaintData }, { data: rmaData }] = await Promise.all([
      admin.get<{ items: Complaint[] }>("/customer-complaints", { params }),
      admin.get<{ items: Rma[] }>("/rma-records", { params }),
    ]);
    const complaint = (suffix: string) => {
      const number = `CQ-E2E-PV42-${suffix}`;
      const item = complaintData.items.find(value => value.complaint_no === number);
      if (!item) throw new Error(`缺少客诉验收单 ${number}`);
      return item;
    };
    const rma = (suffix: string) => {
      const number = `RMA-E2E-PV42-${suffix}`;
      const item = rmaData.items.find(value => value.rma_no === number);
      if (!item) throw new Error(`缺少退货验收单 ${number}`);
      return item;
    };
    await page.addInitScript(({ factoryId, line }) => {
      localStorage.setItem("openqms_locale", "zh-CN");
      localStorage.setItem("current_factory_id", factoryId);
      localStorage.setItem("openqms_product_line", line);
    }, { factoryId: line.factory_id, line: line.code });
    await provideContext({
      admin, factoryId: line.factory_id, customerId: customer.customer_id,
      openComplaint: complaint("OPEN"), respondedComplaint: complaint("RESPONDED"), closedComplaint: complaint("CLOSED"),
      openRma: rma("OPEN"), pendingRma: rma("PENDING"), closedRma: rma("CLOSED"),
      readyToCloseRma: rmaData.items.find(item => item.rma_no === "RMA-E2E-PV42-READY-TO-CLOSE"),
    });
  },
});

async function openQuality(page: Page) {
  await page.goto("/customer-quality");
  const main = page.getByRole("main");
  await expect(main.getByRole("heading", { name: "客户质量", level: 1 })).toBeVisible();
  await main.getByRole("row").filter({ hasText: customerCode }).click();
  return main;
}

async function openDetail(page: Page, resource: "complaints" | "rma", id: string, number: string) {
  await page.goto(`/customer-quality/${resource}/${id}`);
  const main = page.getByRole("main");
  await expect(main.getByRole("heading", { name: new RegExp(number), level: 1 })).toBeVisible();
  return main;
}

async function expectClosureUnchanged(cq: Context, path: string, originalStatus: string) {
  const { data } = await cq.admin.get<{ status: string; closed_at: string | null }>(path, {
    params: { factory_id: cq.factoryId },
    // 表单操作期间，准备数据时的空闲连接可能已被服务端关闭。回读使用新连接。
    httpAgent: false,
  });
  expect(data.status, "缺少结案证据时保留原状态").toBe(originalStatus);
  expect(data.closed_at).toBeNull();
}

async function verifyDownload(page: Page, info: TestInfo, number: string, kind: "客诉" | "RMA") {
  const main = page.getByRole("main");
  const name = /(?:导出|下载).*(?:结案|报告)|(?:结案|报告).*(?:导出|下载)|(?:export|download).*report/i;
  const control = main.getByRole("button", { name }).or(main.getByRole("link", { name })).first();
  await expect(control).toBeVisible();
  const [download] = await Promise.all([page.waitForEvent("download"), control.click()]);
  const output = info.outputPath("closeout.xlsx");
  await download.saveAs(output);
  await info.attach("正式结案工作簿", { path: output });
  const venv = "../backend/.venv/bin/python";
  const python = process.env.E2E_REPORT_PYTHON ?? (existsSync(venv) ? venv : "python3");
  execFileSync(python, [
    "../backend/tests/complaint_rma_gates/closeout_workbook_gate.py", output, "--document", number, "--kind", kind,
  ]);
}

test.describe("客诉与退货业务门禁", () => {
  test.use({ storageState: "e2e/.storage-state/admin.json" });

  test("CQ-01 客诉列表打开对应批次和原始反馈", async ({ page, cq }) => {
    const main = await openQuality(page);
    await main.getByRole("tab", { name: "客诉", exact: true }).click();
    const row = main.getByRole("row").filter({ hasText: cq.openComplaint.complaint_no });
    await expect(row.getByText(batch, { exact: true })).toBeVisible();
    await row.getByRole("button", { name: "处理", exact: true }).click();
    await expect(page).toHaveURL(new RegExp(`/customer-quality/complaints/${cq.openComplaint.complaint_id}$`));
    await expect(main.getByLabel("投诉描述")).toHaveValue(`${batch} PV-42 泵体渗漏`);
  });

  test("CQ-06 仅标记已回复的客诉不能结案", async ({ page, cq }) => {
    const complaint = cq.respondedComplaint;
    expect(complaint.status, "请初始化独立数据库中的结案负例").toBe("responded");
    const main = await openDetail(page, "complaints", complaint.complaint_id, complaint.complaint_no);
    await expect(main.getByRole("button", { name: /^关\s*闭$/ })).toBeDisabled();
    await expectClosureUnchanged(cq, `/customer-complaints/${complaint.complaint_id}`, "responded");
  });

  test("CQ-06 已送达终稿及实际结案凭证可从详情审批结案", async ({ page, cq }) => {
    const scope = { params: { factory_id: cq.factoryId } };
    const tag = crypto.randomUUID().slice(0, 8);
    const receivedDate = new Date(Date.now() - 86_400_000).toISOString().slice(0, 10);
    const { data: created } = await cq.admin.post<Complaint>("/customer-complaints", {
      complaint_no: `CQ-E2E-CLOSE-${tag}`, product_line_code: lineCode, customer_id: cq.customerId,
      product_id: "PV42", batch_no: batch, customer_site: "验证收货地点", customer_case_no: `EXT-${tag}`,
      category: "function", severity: "严重", defect_desc: "来料批次出现渗漏", received_date: receivedDate,
      source: { channel: "manual", reference: `CASE-SOURCE-${tag}` },
    }, scope);
    const path = `/customer-complaints/${created.complaint_id}`;
    await cq.admin.post(`${path}/start-investigation`, {}, scope);
    const { data: reply } = await cq.admin.post<{ version: number }>(`${path}/replies`, {
      stage: "final", text: "完成分析、处置及纠正验证", recipient_customer_id: cq.customerId,
      channel: "manual_record", delivery_status: "delivered", delivery_reference: `DELIVERY-${tag}`,
      delivered_at: new Date(Date.now() - 3_600_000).toISOString(),
    }, scope);
    const disposition = `EXECUTION-${tag}`;
    const correction = `CORRECTION-${tag}`;
    await cq.admin.post(`${path}/closure-evidence`, {
      kind: "disposition", status: "completed", reference: disposition, reason: "按实际执行记录核对完毕",
    }, scope);
    await cq.admin.post(`${path}/closure-evidence`, {
      kind: "corrective_evidence", status: "verified", reference: correction, reason: "按效果验证报告核对通过",
    }, scope);
    await cq.admin.post(`${path}/closure-evidence`, {
      kind: "customer_confirmation", status: "accepted", reference: `ACK-${tag}`, reason: "核对对应终稿版本的客户书面接受",
      reply_version: reply.version,
    }, scope);
    await cq.admin.post(`${path}/mark-responded`, {}, scope);
    const main = await openDetail(page, "complaints", created.complaint_id, created.complaint_no);
    await expect(main.getByText(`DELIVERY-${tag}`, { exact: true })).toBeVisible();
    await main.getByRole("button", { name: /^关\s*闭$/ }).click();
    const dialog = page.getByRole("dialog", { name: "核对凭证并结案" });
    await dialog.getByRole("combobox", { name: "处置凭证编号" }).click();
    await page.getByRole("option", { name: disposition, exact: true }).click();
    await dialog.getByRole("textbox", { name: "纠正证据编号" }).fill(correction);
    await dialog.getByRole("textbox", { name: "结案依据" }).fill("审批人复核实际送达、执行处置及纠正证据");
    const request = page.waitForResponse(response => response.url().includes(`${path}/close`) && response.request().method() === "POST");
    await dialog.getByRole("button", { name: "确认结案", exact: true }).click();
    expect((await request).ok()).toBe(true);
    const { data } = await cq.admin.get<Complaint & { closure_history: { final_reply: { version: number } }[] }>(path, scope);
    expect(data.status).toBe("closed");
    expect(data.closure_history[0].final_reply.version).toBe(reply.version);
  });

  test("CQ-09 未收到实物时分别展示授权 3 件和实收 0 件", async ({ page, cq }) => {
    const { rma_id: id, rma_no: number } = cq.openRma;
    const main = await openDetail(page, "rma", id, number);
    await expect.soft(main.getByText(/(?:授权数量|批准数量)[:：\s]*3/).first()).toBeVisible();
    await expect(main.getByText(/(?:实收数量|实际收货)[:：\s]*0/).first()).toBeVisible();
  });

  test("CQ-14 等待措施的 RMA 缺少实收与处置凭证时不能关闭", async ({ page, cq }) => {
    const rma = cq.pendingRma;
    expect(rma.status, "请初始化独立数据库中的退货结案负例").toBe("action_pending");
    const main = await openDetail(page, "rma", rma.rma_id, rma.rma_no);
    const path = `/rma-records/${rma.rma_id}`;
    let closeRequests = 0;
    page.on("request", request => {
      if (request.method() === "POST" && new URL(request.url()).pathname === `/api${path}/close`) closeRequests++;
    });
    await main.getByRole("button", { name: /^关\s*闭$/ }).click();
    const dialog = page.getByRole("dialog", { name: "RMA 结案凭证" });
    await dialog.getByRole("spinbutton", { name: "实收数量" }).fill("2");
    await dialog.getByRole("spinbutton", { name: "已处置数量" }).fill("2");
    await dialog.getByRole("textbox", { name: "结案结论" }).fill("缺少实收与处置凭证");
    await dialog.getByRole("button", { name: "确认结案" }).click();
    for (const name of ["实收凭证编号", "处置执行凭证编号"]) {
      await expect(dialog.getByRole("textbox", { name })).toHaveAttribute("aria-invalid", "true");
    }
    await expectClosureUnchanged(cq, path, "action_pending");
    expect(closeRequests, "凭证缺失时表单应阻止提交").toBe(0);
  });

  test("CQ-14 审批人核对实收与处置数量后凭证结案", async ({ page, cq }) => {
    const rma = cq.readyToCloseRma;
    if (!rma) throw new Error("请初始化独立数据库中的退货结案正例");
    expect(rma.status).toBe("action_pending");
    const main = await openDetail(page, "rma", rma.rma_id, rma.rma_no);
    await main.getByRole("button", { name: /^关\s*闭$/ }).click();
    const dialog = page.getByRole("dialog", { name: "RMA 结案凭证" });
    await dialog.getByRole("spinbutton", { name: "实收数量" }).fill("2");
    await dialog.getByRole("textbox", { name: "实收凭证编号" }).fill("WH-RECEIPT-E2E-901");
    await dialog.getByRole("spinbutton", { name: "已处置数量" }).fill("1");
    await dialog.getByRole("textbox", { name: "处置执行凭证编号" }).fill("WH-SCRAP-E2E-901");
    await dialog.getByRole("textbox", { name: "结案结论" }).fill("两件实收失效件均已报废");
    await dialog.getByRole("button", { name: "确认结案" }).click();
    await expect(page.getByText("已处置数量必须与实收数量一致")).toBeVisible();

    await dialog.getByRole("spinbutton", { name: "已处置数量" }).fill("2");
    await dialog.getByRole("button", { name: "确认结案" }).click();
    await expect(dialog).toBeHidden();
    const current = await cq.admin.get<{ status: string; closed_at: string | null }>(`/rma-records/${rma.rma_id}`, {
      params: { factory_id: cq.factoryId },
    });
    expect(current.data.status).toBe("closed");
    expect(current.data.closed_at).toBeTruthy();
  });

  test("CQ-15 由 RMA 列表打开同一批次和客诉关联", async ({ page, cq }) => {
    const main = await openQuality(page);
    await main.getByRole("tab", { name: "RMA", exact: true }).click();
    const row = main.getByRole("row").filter({ hasText: cq.openRma.rma_no });
    await expect(row.getByText(batch, { exact: true })).toBeVisible();
    await row.getByRole("button", { name: "分析", exact: true }).click();
    await expect(page).toHaveURL(new RegExp(`/customer-quality/rma/${cq.openRma.rma_id}$`));
    await expect(main.getByLabel("关联客诉 ID")).toHaveValue(cq.openComplaint.complaint_id);
  });

  test("CQ-18 下载的客诉结案文件能核对回复、归责和正式结案", async ({ page, cq }, info) => {
    const complaint = cq.closedComplaint;
    expect(complaint.status).toBe("closed");
    await openDetail(page, "complaints", complaint.complaint_id, complaint.complaint_no);
    await verifyDownload(page, info, complaint.complaint_no, "客诉");
  });

  test("CQ-18 下载的 RMA 结案文件能核对实收与逐件处置", async ({ page, cq }, info) => {
    const rma = cq.closedRma;
    expect(rma.status).toBe("closed");
    await openDetail(page, "rma", rma.rma_id, rma.rma_no);
    await verifyDownload(page, info, rma.rma_no, "RMA");
  });
});

test.describe("客诉与退货只读视角", () => {
  test.use({ storageState: "e2e/.storage-state/viewer.json" });

  test("CQ-19 只读账号查看两类单据，无新建、编辑或审批操作", async ({ page, cq }) => {
    const main = await openQuality(page);
    await main.getByRole("tab", { name: "客诉", exact: true }).click();
    await expect(main.getByRole("row").filter({ hasText: cq.openComplaint.complaint_no })).toBeVisible();
    await expect(main.getByRole("button", { name: "新建客诉" })).toHaveCount(0);
    await main.getByRole("tab", { name: "RMA", exact: true }).click();
    await expect(main.getByRole("row").filter({ hasText: cq.openRma.rma_no })).toBeVisible();
    await expect(main.getByRole("button", { name: "新建 RMA" })).toHaveCount(0);

    const complaint = await openDetail(page, "complaints", cq.openComplaint.complaint_id, cq.openComplaint.complaint_no);
    await expect(complaint.getByLabel("投诉描述")).toBeDisabled();
    await expect(complaint.getByRole("button", { name: /^(?:调\s*查|已回复|取\s*消|关\s*闭|保\s*存|更新关联)$/ })).toHaveCount(0);
    const rma = await openDetail(page, "rma", cq.openRma.rma_id, cq.openRma.rma_no);
    await expect(rma.getByLabel("分析结果")).toBeDisabled();
    await expect(rma.getByRole("button", { name: /^(?:分\s*析|等待措施|取\s*消|关\s*闭|保\s*存|更新关联)$/ })).toHaveCount(0);
  });
});
