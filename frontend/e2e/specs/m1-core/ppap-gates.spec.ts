import { execFileSync } from "node:child_process";
import path from "node:path";
import { expect, test as base, type Page } from "../../fixtures/contrast";
import { getSeedState } from "../../fixtures/seed-state";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";

const productLine = "DC-DC-100-E2E";
const ppapPath = "/ppap";
const evidence = [
  [/零件提交保证书|warrant/i, "PSW-PV42 V1", "psw.md"],
  [/控制计划|control plan/i, "CP-PV42 V2", "control-plan.md"],
  [/尺寸结果|dimensional/i, "DIM-PV42 V2", "dimensions.md"],
  [/过程 FMEA|process FMEA/i, "PFMEA-PV42 V1", "pfmea.md"],
  [/测量系统分析|measurement system/i, "MSA-PV42 V1", "msa.md"],
  [/初始过程研究|initial process/i, "SPC-PV42 V1", "spc.md"],
] as const;
const customerFiles = new Set(["psw.md", "control-plan.md", "dimensions.md"]);
const evidenceContents: Record<string, string> = {
  "psw.md": "# PSW-PV42 V1\nPV-42 泵体，图纸 B 版。客户 A，Level 3 初次提交。登记试产批次 PV42-TR01。",
  "control-plan.md": "# CP-PV42 V2\nOP20 检查 SC-20 密封圈装配到位并量测 PC-20 导向套定位间隙。",
  "dimensions.md": "# DIM-PV42 V2\n图纸 B 版，样件 PV42-TR01-C1-01，PC-20 实测 0.09 mm，上限 0.10 mm。",
  "pfmea.md": "# PFMEA-PV42 V1\nOP20 分析密封圈漏装及偏位风险。",
  "msa.md": "# MSA-PV42 V1\n试产间隙位移量仪测量系统分析。",
  "spc.md": "# SPC-PV42 V1\nPV42-TR01 的 PC-20 单侧能力分析。",
};

type Submission = {
  id: string;
  number: string;
  factory: string;
  stage: (action: "submit" | "approve") => Promise<void>;
};

const test = base.extend<{ submission: Submission; level: number }>({
  level: [3, { option: true }],
  submission: async ({ page, level }, run) => {
    const admin = await seededSession("admin");
    const seed = await getSeedState();
    const line = seed.product_lines.find(item => item.code === productLine);
    const factory = seed.factories.find(item => item.id === line?.factory_id);
    if (!line || !factory) throw new Error("缺少 PPAP 浏览器测试的工厂或产品线");
    const params = { factory_id: factory.id };
    const { data: suppliers } = await admin.get("/suppliers", {
      params: { ...params, search: "D3 E2E Supplier" },
    });
    const supplier = (suppliers.items as { supplier_no: string; supplier_id: string }[])
      .find(item => item.supplier_no === "D3-SUP-E2E-001");
    if (!supplier) throw new Error("缺少 PPAP 浏览器测试的预置供应商");
    const { data } = await admin.post(ppapPath, {
      supplier_id: supplier.supplier_id,
      part_no: "PV-42",
      part_name: "PV-42 泵体",
      customer_name: "客户 A",
      product_line_code: line.code,
      submission_level: level,
      submission_direction: "outbound",
      drawing_revision: "B",
      trial_batch_no: "PV42-TR01",
      customer_requirement_version: "CSR-A-V1",
      submission_reason: "初次提交",
      manufacturing_site: factory.name,
      manufacturing_scope: { process: "OP20", tool: "T-20", cavities: ["C1", "C2"] },
    }, { params });
    const url = ppapPath + "/" + data.submission_id;
    await page.addInitScript(({ factoryId, lineCode }) => {
      localStorage.setItem("openqms_locale", "zh-CN");
      localStorage.setItem("current_factory_id", factoryId);
      localStorage.setItem("openqms_product_line", lineCode);
    }, { factoryId: factory.id, lineCode: line.code });
    try {
      await run({
        id: data.submission_id,
        number: data.ppap_no,
        factory: factory.name,
        stage: async action => {
          if (action === "approve") {
            const { data: record } = await admin.get(url, { params });
            for (const item of record.elements as { element_id: string; element_name: string; required: boolean }[]) {
              const source = evidence.find(([name]) => name.test(item.element_name));
              if (!source && !item.required) continue;
              const filename = source?.[2];
              if (filename) {
                const file = new FormData();
                file.append("file", new Blob([evidenceContents[filename]], { type: "text/markdown" }), filename);
                await admin.put(`${url}/elements/${item.element_id}/evidence`, file, { params });
              }
              await admin.put(url + "/elements/" + item.element_id, {
                status: "approved",
                notes: "已核对试生产证据",
                file_url: filename ? undefined : `/controlled/PV42/retained/${item.element_id}`,
                disposition: filename && customerFiles.has(filename) ? "submit" : "retain",
                source_version: source?.[1],
              }, { params });
            }
          }
          await admin.post(url + "/transition", { action }, { params });
        },
      });
    } finally {
      const { data: current } = await admin.get(url, { params });
      // This E2E stack's test database is isolated. Reviewed samples retain history.
      if (current.status === "draft") {
        await admin.delete(url, { params });
      }
    }
  },
});

async function openSubmission(page: Page, submission: Submission) {
  await page.goto(ppapPath + "/" + submission.id);
  await expect(page.getByRole("heading", { name: new RegExp(submission.number) })).toBeVisible();
}

test.describe("Level 1 材料清单", () => {
  test.use({ storageState: "e2e/.storage-state/manager.json", level: 1 });

  test("PPAP-02 标明对客提交材料和留存备查材料", async ({ page, submission }) => {
    await openSubmission(page, submission);
    const psw = page.getByRole("row").filter({ hasText: /零件提交保证书|part submission warrant/i });
    const pfmea = page.getByRole("row").filter({ hasText: /过程 FMEA|process FMEA/i });
    await expect(psw).toBeVisible();
    await expect(pfmea).toBeVisible();
    await expect.soft(psw.getByRole("cell", { name: /^(提交|随包提交|submit)$/i })).toBeVisible();
    await expect(pfmea.getByRole("cell", { name: /留存备查|retain/i })).toBeVisible();
  });
});

test.describe("质量负责人", () => {
  test.use({ storageState: "e2e/.storage-state/manager.json" });

  test("PPAP-09 内审退回记录原因", async ({ page, submission }) => {
    await submission.stage("submit");
    await openSubmission(page, submission);
    const returnToEngineer = page.getByRole("button", { name: /^(驳\s*回|退\s*回|reject)$/i });
    await expect(returnToEngineer).toBeEnabled();
    await returnToEngineer.click();
    const reason = "尺寸报告未覆盖第二个型腔";
    const dialog = page.getByRole("dialog");
    await dialog.getByRole("textbox").fill(reason);
    const [reply] = await Promise.all([
      page.waitForResponse(response => response.request().method() === "POST"
        && new URL(response.url()).pathname === "/api/ppap/" + submission.id + "/transition"),
      dialog.getByRole("button", { name: /确\s*定|确\s*认|(^OK$)/i }).click(),
    ]);
    expect(reply.ok(), await reply.text()).toBe(true);
    await expect(dialog).toBeHidden();
    await expect(page.getByRole("status").filter({ hasText: reason })).toBeVisible();
  });

  test("PPAP-11 内审通过后页面单独显示客户仍待提交", async ({ page, submission }) => {
    await submission.stage("submit");
    await submission.stage("approve");
    await openSubmission(page, submission);
    await expect.soft(page.getByText(/内审通过|内部评审通过|internally approved/i).first()).toBeVisible();
    await expect(page.getByText(/待提交客户|待对客提交|等待提交客户|还未提交客户|awaiting customer submission/i).first())
      .toBeVisible();
  });

  test("PPAP-15 下载对客资料包并关闭页面独立读取", async ({ page, submission }, info) => {
    await submission.stage("submit");
    await submission.stage("approve");
    await openSubmission(page, submission);
    const name = /(?:导出|下载).*(?:对客|提交|PPAP)|(?:对客|提交|PPAP).*(?:导出|下载)|export.*submission/i;
    const exportButton = page.getByRole("button", { name }).or(page.getByRole("link", { name })).first();
    await expect(exportButton, "应有独立的对客资料包下载入口").toBeVisible();
    const [download] = await Promise.all([page.waitForEvent("download"), exportButton.click()]);
    const file = info.outputPath(path.basename(download.suggestedFilename()));
    await download.saveAs(file);
    await info.attach("PPAP 对客资料包", { path: file });
    await page.close();
    execFileSync("python3", [
      "../backend/tests/ppap/ppap_package_gate.py", file, "--audience", "customer",
      "--package-no", submission.number, "--factory", submission.factory,
    ]);
  });
});

test.describe("只读用户", () => {
  test.use({ storageState: "e2e/.storage-state/viewer.json" });

  test("PPAP-16 可查看获授权草稿", async ({ page, submission }) => {
    await openSubmission(page, submission);
    await expect(page.getByText("草稿", { exact: true })).toBeVisible();
    await expect(page.getByText("客户 A", { exact: true })).toBeVisible();
  });

  test("PPAP-16 无权操作的送审、删除和证据编辑入口不可用", async ({ page, submission }) => {
    await openSubmission(page, submission);
    const writes = page.getByRole("button", { name: /提交审查|提交内审|(?:^|\s)删\s*除$|编辑元素|编辑证据/i });
    await expect(writes.and(page.locator("button:enabled")), "只读用户不能执行写操作").toHaveCount(0);
  });
});
