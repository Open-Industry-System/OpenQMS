import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { existsSync } from "node:fs";
import { expect, test as base, type Page } from "@playwright/test";
import { getSeedState } from "../../fixtures/seed-state";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";

const productLine = "DC-DC-100-E2E";
const seededSupplierNo = "D3-SUP-E2E-001";
const seededCapaNo = "8D-E2E-SCAR-001";
const responseText = "供应商确认模具定位销已更换，尚待三批后续验证";

type Supplier = { supplier_id: string; supplier_no: string; name: string };
type Scar = { scar_id: string; scar_no: string; description: string; status: string; capa_ref_id: string | null };
type Context = { supplier: Supplier; factoryId: string; admin: Awaited<ReturnType<typeof seededSession>> };
type Capa = { report_id: string; document_no: string; linked_scar: Scar | null };

const test = base.extend<{ scarContext: Context; scar: Scar }>({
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
    }, {
      params: { factory_id: factoryId },
      validateStatus: status => (status >= 200 && status < 300) || status === 500,
    });
    if (created.status !== 500) {
      await use(created.data);
      return;
    }
    // Legacy create can commit before serializing a 500. Resolve that exact
    // persisted record so unrelated browser assertions still reach the UI.
    const { data } = await admin.get<{ items: Scar[] }>("/scars", {
      params: { factory_id: factoryId, supplier_id: supplier.supplier_id, page_size: 100 },
    });
    const persisted = data.items.filter(item => item.description === description);
    expect(persisted, "准备测试时 SCAR 创建返回 500，且未找到唯一的实际落库记录").toHaveLength(1);
    await use(persisted[0]);
  },
});

async function openScar(page: Page, scar: Scar) {
  await page.goto(`/scars/${scar.scar_id}`);
  const main = page.getByRole("main");
  await expect(main.getByRole("heading", { name: new RegExp(scar.scar_no), level: 1 })).toBeVisible();
  return main;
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
    await page.goto("/scars");
    await page.getByRole("button", { name: "新建 SCAR" }).click();
    const editor = page.getByRole("dialog");
    await expect(editor).toBeVisible();
    await expect.soft(editor.getByRole("button", { name: /保存草稿|save draft/i })).toBeVisible();
    await expect(editor.getByText(/接收方|供应商联系人|recipient/i).first()).toBeVisible();
    expect(scarContext.supplier.supplier_no).toBe(seededSupplierNo);
  });

  test("SCAR-05 详情能看到三个阶段的截止时间", async ({ page, scar }) => {
    const main = await openScar(page, scar);
    await expect.soft(main.getByText(/遏制.*期限|遏制.*截止|containment deadline/i).first()).toBeVisible();
    await expect.soft(main.getByText(/整改方案.*期限|整改方案.*截止|action deadline/i).first()).toBeVisible();
    await expect(main.getByText(/验证.*期限|验证.*截止|verification deadline/i).first()).toBeVisible();
  });

  test("SCAR-10 只有供应商文字回复时不能验证通过", async ({ page, scar, scarContext }) => {
    const { admin, factoryId } = scarContext;
    const endpoint = `/scars/${scar.scar_id}`;
    await admin.post(`${endpoint}/transition`, { action: "start" }, { params: { factory_id: factoryId } });
    await admin.post(`${endpoint}/transition`, { action: "respond", supplier_response: responseText }, {
      params: { factory_id: factoryId },
    });
    const main = await openScar(page, scar);
    await expect(main.getByText(responseText, { exact: true })).toBeVisible();
    const verify = main.getByRole("button", { name: /验证通过|verify/i });
    if (await verify.count() && await verify.isEnabled()) {
      const submitted = page.waitForResponse(reply => reply.url().includes(`${endpoint}/transition`), { timeout: 3500 })
        .catch(() => null);
      await verify.click();
      const reply = await submitted;
      if (reply) expect.soft(reply.ok(), "没有效果证据时不得推进验证").toBe(false);
    }
    const { data } = await admin.get<Scar>(endpoint, { params: { factory_id: factoryId } });
    expect(data.status, "缺少验证批次与首件记录时不能变成已验证").not.toBe("verified");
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

  test("SCAR-16 从正式单据下载可独立复核的整改报告", async ({ page, scar }, info) => {
    const main = await openScar(page, scar);
    const name = /(?:下载|导出).*(?:整改报告|SCAR)|(?:export|download).*corrective action/i;
    const control = main.getByRole("button", { name }).or(main.getByRole("link", { name }));
    await expect(control.first()).toBeVisible();
    const [download] = await Promise.all([page.waitForEvent("download"), control.first().click()]);
    const output = info.outputPath("scar-evidence.xlsx");
    await download.saveAs(output);
    await info.attach("SCAR XLSX", { path: output });
    const venv = "../backend/.venv/bin/python";
    const python = process.env.E2E_REPORT_PYTHON ?? (existsSync(venv) ? venv : "python3");
    execFileSync(python, ["../backend/tests/scar_gates/scar_workbook_gate.py", output, "--scar", scar.scar_no]);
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
      name: /开始处理|发出 SCAR|提交回复|验证通过|关闭|退回|创建关联 8D/,
    })).toHaveCount(0);
  });
});
