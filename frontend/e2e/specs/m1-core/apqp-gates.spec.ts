import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import path from "node:path";
import { expect, test as base, type Page } from "@playwright/test";
import { getSeedState } from "../../fixtures/seed-state";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";

const lineCode = "DC-DC-100-E2E";
const apqpPath = "/apqp-projects";
const submitLabel = /提交审批|提交评审|submit.*review/i;
const approveLabel = /审批通过|批准阶段|approve/i;
const rejectLabel = /驳\s*回|退\s*回|reject/i;
const sopDate = "2030-02-01";

type Project = {
  id: string;
  code: string;
  factory: string;
  productLine: string;
  submitForReview: () => Promise<void>;
};

const test = base.extend<{ project: Project; conceptReview: boolean }>({
  conceptReview: [false, { option: true }],
  project: async ({ page, conceptReview }, run) => {
    const admin = await seededSession("admin");
    const manager = await seededSession("manager");
    const seed = await getSeedState();
    const line = seed.product_lines.find(item => item.code === lineCode);
    const factory = seed.factories.find(item => item.id === line?.factory_id);
    if (!line || !factory) throw new Error("缺少 APQP 浏览器测试工厂或产品线");
    const scope = { params: { factory_id: factory.id } };
    const name = "PV-42 泵体门禁 " + randomUUID().slice(0, 8);
    const { data: reviewer } = await manager.get("/auth/me");
    const response = await admin.post(apqpPath, {
      project_name: name,
      product_name: "PV-42 泵体",
      part_no: "PV-42",
      product_line_code: line.code,
      customer_name: "客户 A",
      manufacturing_site: "苏州装配车间",
      drawing_revision: "B",
      customer_requirement_version: "CSR-A-V1",
      checklist: { version: "APQP-CSR-A-V1" },
      gate_zero_required: conceptReview,
      gate_zero: conceptReview
        ? { status: "pending" }
        : { status: "not_applicable", reason: "既有项目沿用", basis: "CSR-A-V1 §3" },
      target_sop_date: sopDate,
      project_owner_id: reviewer.user_id,
      team_members: [{ user_id: reviewer.user_id, name: reviewer.display_name, role: "质量负责人" }],
    }, { ...scope, validateStatus: status => status === 200 || status === 201 || status === 500 });

    let record = response.data;
    if (response.status === 500) {
      // The create route can commit before response serialization fails.
      // APQP-01 tests that response; recover only this exact test project here.
      const { data } = await admin.get(apqpPath, { params: { ...scope.params, page_size: 100 } });
      record = (data.items as { project_name: string }[]).find(item => item.project_name === name);
    }
    if (!record?.project_id) throw new Error("APQP 夹具未持久化，HTTP " + response.status);

    const id: string = record.project_id;
    await page.addInitScript(({ factoryId, productLine }) => {
      localStorage.setItem("openqms_locale", "zh-CN");
      localStorage.setItem("current_factory_id", factoryId);
      localStorage.setItem("openqms_product_line", productLine);
    }, { factoryId: factory.id, productLine: line.code });
    // Projects have no delete action. Distinct names keep runs independent in the E2E database.
    await run({
      id, code: record.project_code, factory: factory.name, productLine: line.name,
      submitForReview: async () => {
        await admin.put(apqpPath + "/" + id, {
          stage_evidence: {
            customer_requirements: "CSR-A-V1",
            quality_target: "试产气密全部符合",
            delivery_target: sopDate,
            feasibility: "FEAS-PV42 V1 已确认",
            special_characteristic_source: "PV-42-B/SC-20",
            initial_bom: "BOM-PV42 V1",
            initial_flow: "PFD-PV42 V1",
            risk_owner: reviewer.display_name,
            supplier_risk: "密封圈供应商产能已核实",
          },
        }, scope);
        await admin.post(apqpPath + "/" + id + "/transition", { action: "submit_gate" }, scope);
      },
    });
  },
});

async function openProject(page: Page, project: Project) {
  await page.goto("/apqp/" + project.id);
  await expect(page.getByRole("heading", { name: new RegExp(project.code) })).toBeVisible();
}

async function phaseDecision(page: Page, project: Project, button: RegExp) {
  const action = page.getByRole("button", { name: button });
  await expect(action).toBeEnabled();
  const [reply] = await Promise.all([
    page.waitForResponse(response => response.request().method() === "POST"
      && new URL(response.url()).pathname === "/api" + apqpPath + "/" + project.id + "/transition"),
    action.click(),
  ]);
  return reply;
}

test.describe("立项前评审", () => {
  test.use({ storageState: "e2e/.storage-state/manager.json", conceptReview: true });
  test("APQP-02 项目显示适用的 Gate 0 和清单版本", async ({ page, project }) => {
    await openProject(page, project);
    await expect.soft(page.getByText(/Gate\s*0|立项前概念评审/i).first(),
      "要求 Gate 0 的项目应标出其评审").toBeVisible();
    await expect(page.getByText("APQP-CSR-A-V1", { exact: true })).toBeVisible();
  });
});

test.describe("质量负责人", () => {
  test.use({ storageState: "e2e/.storage-state/manager.json" });

  test("APQP-03 缺少客户要求或可行性证据不能完成第一阶段", async ({ page, project }) => {
    await openProject(page, project);
    const submitted = await phaseDecision(page, project, submitLabel);
    const decision = submitted.ok() ? await phaseDecision(page, project, approveLabel) : submitted;
    expect([400, 409, 422], "第一阶段仍缺可行性评审和风险责任人").toContain(decision.status());
    const { data } = await (await seededSession("manager")).get(apqpPath + "/" + project.id);
    expect(data.current_phase).toBe(1);
    expect(data.phase_1_completed_at).toBeNull();
  });

  test("APQP-13 退回意见和原阶段保留在评审历史", async ({ page, project }) => {
    await project.submitForReview();
    await openProject(page, project);
    const reason = "策划评审退回，需补齐密封圈采购可行性记录";
    await page.getByPlaceholder(/门控审批意见|评审意见|review comment/i).fill(reason);
    const reply = await phaseDecision(page, project, rejectLabel);
    expect(reply.ok(), await reply.text()).toBe(true);
    await expect(page.getByText(reason, { exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: submitLabel })).toBeEnabled();
    const data = await reply.json();
    expect(data.current_phase).toBe(1);
    expect(data.phase_1_completed_at).toBeNull();
  });

  test("APQP-14 评审人可记录限定范围的准备工作和期限", async ({ page, project }) => {
    await project.submitForReview();
    await openProject(page, project);
    const conditional = page.getByRole("button", { name: /带条件|限定准备|conditional/i });
    await expect(conditional, "评审应能记录有限准备工作，不代替正式放行").toBeVisible();
    await conditional.click();
    const form = page.getByRole("dialog");
    await expect(form.getByText(/责任人|owner/i).first()).toBeVisible();
    await expect(form.getByText(/截止|完成期限|due date/i).first()).toBeVisible();
    await expect(form.getByText(/准许.*工作|允许.*范围|authorized scope/i).first()).toBeVisible();
  });

  test("APQP-18 下载项目结果后关闭网页独立核对范围", async ({ page, project }, info) => {
    await openProject(page, project);
    const name = /(?:导出|下载).*(?:结果|阶段|报告)|(?:结果|阶段|报告).*(?:导出|下载)|export.*report/i;
    const exportControl = page.getByRole("button", { name }).or(page.getByRole("link", { name })).first();
    await expect(exportControl, "项目应提供独立可读的阶段结果").toBeVisible();
    const [download] = await Promise.all([page.waitForEvent("download"), exportControl.click()]);
    const file = info.outputPath(path.basename(download.suggestedFilename()));
    await download.saveAs(file);
    await info.attach("APQP 阶段结果", { path: file });
    await page.close();
    execFileSync("python3", [
      "../backend/tests/apqp/apqp_report_gate.py", file,
      "--project", project.code, "--factory", project.factory, "--product-line", project.productLine, "--initial",
    ]);
  });
});

test.describe("只读用户", () => {
  test.use({ storageState: "e2e/.storage-state/viewer.json" });

  test("APQP-17 能看授权项目，不能修改或作评审决定", async ({ page, project }) => {
    await project.submitForReview();
    await openProject(page, project);
    await expect(page.getByText("客户 A", { exact: true })).toBeVisible();
    const writes = page.getByRole("button", {
      name: /编\s*辑|提交审批|审批通过|驳\s*回|取\s*消项目|edit|approve|reject/i,
    });
    await expect(writes.and(page.locator("button:enabled"))).toHaveCount(0);
  });
});
