import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import { expect, test as base, type Locator, type Page } from "../../fixtures/contrast";
import { getSeedState } from "../../fixtures/seed-state";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";

const lineCode = "DC-DC-100-E2E";
const period = "2026-11";
const numbers = {
  active: "QG-E2E-PV42-ACTIVE",
  boundary: "QG-E2E-PV42-BOUND",
  draft: "QG-E2E-PV42-DRAFT",
  pending: "QG-E2E-PV42-PENDING",
  unassigned: "QG-E2E-PV42-UNASSIGN",
  other: "QG-E2E-PV42-OTHER",
  export: "QG-E2E-PV42-EXPORT",
};

type Goal = {
  goal_id: string;
  doc_no: string;
  name: string;
  actual_value: string | null;
  approved_by: string | null;
  approved_at: string | null;
  product_line_code: string;
  status: string;
};
type Goals = Record<keyof typeof numbers, Goal>;

const test = base.extend<{ goals: Goals; factoryId: string }>({
  factoryId: async ({}, use) => {
    const { product_lines } = await getSeedState();
    const line = product_lines.find(item => item.code === lineCode);
    if (!line) throw new Error(`缺少质量目标验收产品线 ${lineCode}`);
    await use(line.factory_id);
  },
  goals: async ({ page, factoryId }, use) => {
    const admin = await seededSession("admin");
    const { data } = await admin.get<{ items: Goal[] }>("/quality-goals", {
      params: { page_size: 1000, factory_id: factoryId },
    });
    const goals = Object.fromEntries(Object.entries(numbers).map(([key, number]) => {
      const goal = data.items.find(item => item.doc_no === number);
      if (!goal) throw new Error(`缺少验收目标 ${number}，请运行 tests.quality_goal_gates.seed_browser`);
      return [key, goal];
    })) as Goals;
    await page.addInitScript(({ code, factory }) => {
      localStorage.setItem("openqms_locale", "zh-CN");
      localStorage.setItem("current_factory_id", factory);
      localStorage.setItem("openqms_product_line", code);
    }, { code: lineCode, factory: factoryId });
    await use(goals);
  },
});

function goalRow(main: Locator, goal: Goal) {
  return main.getByRole("row").filter({ hasText: goal.name });
}

function control(scope: Locator, label: string | RegExp) {
  return scope.getByRole("button", { name: label }).or(scope.getByRole("link", { name: label }));
}

async function goalList(page: Page) {
  await page.goto("/quality-goals");
  const main = page.getByRole("main");
  await expect(main.getByRole("heading", { level: 1, name: /^(质量目标|质量目标列表)$/ })).toBeVisible();
  return main;
}

async function workbench(page: Page) {
  await page.goto("/dashboard");
  const main = page.getByRole("main");
  await expect(main.getByRole("heading", { level: 1, name: /^(质量工作台|质量仪表盘)$/ })).toBeVisible();
  return main;
}

async function confirmNovember(goal: Goal) {
  const manager = await seededSession("manager");
  const resultPath = `/quality-goals/${goal.goal_id}/results/${period}`;
  const breakdown = await manager.post<{ result_id: string }>(`${resultPath}/calculate`, {
    as_of: "2026-11-30T16:00:00Z",
  });
  expect(breakdown.data.result_id).toBeTruthy();
  const confirmed = await manager.post(`${resultPath}/confirm`, { result_id: breakdown.data.result_id });
  expect(confirmed.status).toBeGreaterThanOrEqual(200);
  expect(confirmed.status).toBeLessThan(300);
}

test.describe("质量目标只读视角", () => {
  test.use({ storageState: "e2e/.storage-state/viewer.json" });

  test("QG-12 QG-17 Viewer 查看授权目标和达成状态", async ({ page, goals }) => {
    const main = await goalList(page);
    const goal = goalRow(main, goals.active);
    await expect(goal).toContainText(/目标\s*[:：]\s*≥\s*98%/);
    await expect(goal).toContainText(/实际\s*[:：]\s*96%/);
    await expect(goal.getByText(/^(未达成|未达标)$/)).toBeVisible();
    await expect(goal.getByText("月度", { exact: true })).toBeVisible();
    await expect(control(goal, /更新值|更新实际值|编辑|提交|批准|停用/)).toHaveCount(0);
    await expect(control(main, /新建目标/)).toHaveCount(0);
  });

  test("QG-07 等于 ≥98% 的实际值判为达成", async ({ page, goals }) => {
    const main = await goalList(page);
    const goal = goalRow(main, goals.boundary);
    await expect(goal).toContainText(/实际\s*[:：]\s*98%/);
    await expect(goal.getByText(/^(已达成|已达标)$/)).toBeVisible();
  });

  test("QG-17 Viewer 的目标列表只显示已共享状态", async ({ page, goals }) => {
    const main = await goalList(page);
    await expect(goalRow(main, goals.active)).toBeVisible();
    await expect(goalRow(main, goals.draft)).toHaveCount(0);
    await expect(goalRow(main, goals.pending)).toHaveCount(0);
  });

  test("QG-17 同厂未授权的目标不可通过直接读取获得", async ({ page, goals, factoryId }) => {
    const main = await goalList(page);
    await expect(goalRow(main, goals.active)).toBeVisible();
    await expect(goalRow(main, goals.other)).toHaveCount(0);
    expect(goals.other.product_line_code).not.toBe(goals.active.product_line_code);

    const token = await page.evaluate(() => localStorage.getItem("access_token"));
    expect(token).toBeTruthy();
    const request = (goal: Goal) => page.request.get(`/api/quality-goals/${goal.goal_id}`, {
      params: { factory_id: factoryId },
      headers: { Authorization: `Bearer ${token}` },
    });
    expect((await request(goals.active)).ok()).toBeTruthy();
    const denied = await request(goals.other);
    expect([403, 404]).toContain(denied.status());
  });
});

test.describe("质量目标编制者视角", () => {
  test.use({ storageState: "e2e/.storage-state/engineer.json" });

  test("QG-17 Engineer 从我的目标定位本人记录，审批留给 Manager", async ({ page, goals }) => {
    const main = await goalList(page);
    await expect(goalRow(main, goals.unassigned)).toBeVisible();
    await main.getByRole("tab", { name: "我的目标" }).click();
    await expect(goalRow(main, goals.active)).toBeVisible();
    await expect(goalRow(main, goals.unassigned)).toHaveCount(0);
    const pending = goalRow(main, goals.pending);
    await expect(pending.getByText("待审批", { exact: true })).toBeVisible();
    await expect(control(pending, /批准|通过|驳回/)).toHaveCount(0);
  });

  test("QG-17 Engineer 无法在目标列表更新他人负责的实际值", async ({ page, goals }) => {
    const main = await goalList(page);
    await expect(goalRow(main, goals.active)).toBeVisible();
    const unassigned = goalRow(main, goals.unassigned);
    await expect(unassigned).toBeVisible();
    await expect(control(unassigned, /更新值|更新实际值|补录实绩/)).toHaveCount(0);
  });

  test("QG-06 实绩下钻显示 48／50 及原检与复检关系", async ({ page, goals }) => {
    const main = await goalList(page);
    const goal = goalRow(main, goals.active);
    await expect(goal).toContainText("96%");
    const evidence = control(goal, /查看来源|数据来源|查看明细|复算依据/);
    await expect(evidence).toBeVisible();
    await evidence.click();
    const detail = page.getByRole("dialog").or(page.getByRole("region", { name: /实绩明细|实绩来源|计算依据/ }));
    await expect(detail.getByText(/48\s*[／/]\s*50/)).toBeVisible();
    await expect(detail.getByText(/L1120/).first()).toBeVisible();
    await expect(detail.getByText(/复检.*(?:不计入|排除|去重)/).first()).toBeVisible();
  });

  test("QG-12 工作台可打开 11 月目标、实际值和差距", async ({ page, goals }) => {
    // The dashboard defaults to the last completed month. Request the seeded November period.
    await page.route("**/api/dashboard/widgets?*", route => {
      const url = new URL(route.request().url());
      if (!url.searchParams.has("period")) url.searchParams.set("period", period);
      return route.continue({ url: url.href });
    });
    const main = await workbench(page);
    const entry = control(main, /PV-42 来料批次合格率|质量目标/);
    await expect(entry).toBeVisible();
    await entry.click();
    const result = goalRow(main, goals.active).or(main.getByRole("region", { name: goals.active.name }));
    await expect(result).toContainText(/2026-11|2026\s*年\s*11\s*月/);
    await expect(result).toContainText("98%");
    await expect(result).toContainText("96%");
    await expect(result).toContainText(/2\s*个百分点/);
  });

  test("QG-13 已确认未达标的目标在本人我的任务中有一条跟进", async ({ page, goals }) => {
    const main = await workbench(page);
    await expect(main.getByText("我的任务", { exact: true })).toBeVisible();
    await confirmNovember(goals.active);
    await page.reload();
    const tasks = main.getByRole("region", { name: "我的任务" });
    const followUp = control(tasks, /PV-42 来料批次合格率/);
    await expect(followUp).toHaveCount(1);
    await followUp.click();
    const detail = page.getByRole("dialog").or(main.getByRole("region", { name: /目标跟进|任务详情/ }));
    await expect(detail).toContainText(/2026-11|2026\s*年\s*11\s*月/);
    await expect(detail).toContainText(/截止|期限/);
    await expect(detail).toContainText(/未达标|未达成|96%/);
  });
});

async function confirmOnce(page: Page, goal: Goal, action: string) {
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText(goal.doc_no);
  const confirm = control(dialog, /确\s*认/);
  const endpoint = `/api/quality-goals/${goal.goal_id}/${action}`;
  let writes = 0;
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  const pattern = `**${endpoint}`;
  await page.route(pattern, async route => {
    writes++;
    await pending;
    await route.continue();
  });
  const result = page.waitForResponse(r => new URL(r.url()).pathname === endpoint && r.request().method() === "POST");
  try {
    await confirm.dblclick();
    await expect.poll(() => writes).toBe(1);
    await expect(control(dialog, /取\s*消/)).toBeDisabled();
  } finally {
    release();
  }
  const response = await result;
  expect(response.ok()).toBeTruthy();
  await expect(dialog).toBeHidden();
  expect(writes).toBe(1);
  await page.unroute(pattern);
  return response.json() as Promise<Goal>;
}

test.describe("质量目标审批者视角", () => {
  test.use({ storageState: "e2e/.storage-state/manager.json" });

  test("QG-04 Manager 批准已提交目标并记录审批人", async ({ page, goals }) => {
    const main = await goalList(page);
    const pending = goalRow(main, goals.pending);
    await expect(pending.getByText("待审批", { exact: true })).toBeVisible();

    const approve = control(pending, /批准|通过/);
    let attempts = 0;
    page.on("request", request => {
      if (request.url().endsWith(`/${goals.pending.goal_id}/approve`)) attempts++;
    });
    await approve.dblclick();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toContainText(goals.pending.name);
    await expect(dialog).toContainText("V1");
    await control(dialog, /取\s*消/).click();
    await expect(dialog).toBeHidden();
    expect(attempts).toBe(0);
    await approve.click();
    const approved = await confirmOnce(page, goals.pending, "approve");
    expect(attempts).toBe(1);
    const manager = await seededSession("manager");
    const { data: identity } = await manager.get<{ user_id: string }>("/auth/me");
    expect(approved.approved_by).toBe(identity.user_id);
    expect(approved.approved_at).toBeTruthy();
    await expect(pending.getByText("生效中", { exact: true })).toBeVisible();
    await page.reload();
    await expect(pending.getByText("生效中", { exact: true })).toBeVisible();
  });

  test("QG-04 提交、撤回、重提和驳回均只写一次，失败保留理由", async ({ page, goals }) => {
    const goal = goals.draft;
    const row = goalRow(await goalList(page), goal);
    const dialog = page.getByRole("dialog");
    const manager = await seededSession("manager");
    const path = `/quality-goals/${goal.goal_id}`;
    const submit = async () => {
      await control(row, /提\s*交/).click();
      await confirmOnce(page, goal, "submit");
      await expect(row.getByText("待审批", { exact: true })).toBeVisible();
    };
    await submit();
    await control(row, /撤\s*回/).click();
    await confirmOnce(page, goal, "withdraw");
    await expect(row.getByText("草稿", { exact: true })).toBeVisible();
    await submit();
    await control(row, /驳\s*回/).click();
    await expect(dialog).toContainText("V2");
    const reason = dialog.getByRole("textbox");
    const confirm = control(dialog, /确\s*认/);
    await reason.fill("   ");
    await expect(confirm).toBeDisabled();
    const text = "请补充抽样依据";
    await reason.fill(text);
    await page.route(`**/api${path}/reject`, route => route.fulfill({
      status: 500, json: { detail: "暂时无法驳回" },
    }), { times: 1 });
    await confirm.click();
    await expect(page.getByText("暂时无法驳回")).toBeVisible();
    await expect(reason).toHaveValue(text);
    expect((await manager.get(path)).data.status).toBe("pending");
    await confirmOnce(page, goal, "reject");
    await page.reload();
    await expect(row.getByText("草稿", { exact: true })).toBeVisible();
    expect((await manager.get(path)).data.reject_reason).toBe(text);
  });

  test("QG-04 旧弹窗不能驳回另一会话重提的新版本", async ({ page, goals }) => {
    const manager = await seededSession("manager");
    const path = `/quality-goals/${goals.draft.goal_id}`;
    const { data: original } = await manager.post(path + "/submit");
    const row = goalRow(await goalList(page), goals.draft);
    const dialog = page.getByRole("dialog");
    try {
      await control(row, /驳\s*回/).click();
      await expect(dialog).toContainText(`V${original.version}`);
      await dialog.getByRole("textbox").fill("仅适用于旧版本");
      await manager.post(path + "/withdraw", { version: original.version });
      const { data: replacement } = await manager.post(path + "/submit");
      expect(replacement.version).toBeGreaterThan(original.version);
      await control(dialog, /确\s*认/).click();
      await expect(page.getByText("送审版本已更新，请刷新后再操作")).toBeVisible();
      await expect(dialog).toBeHidden();
      const { data } = await manager.get(path);
      expect(data.status).toBe("pending");
      expect(data.version).toBe(replacement.version);
      await control(row, /驳\s*回/).click();
      await expect(dialog).toContainText(`V${replacement.version}`);
      await expect(dialog.getByRole("textbox")).toHaveValue("");
    } finally {
      const { data } = await manager.get(path);
      if (data.status === "pending") await manager.post(path + "/withdraw", { version: data.version });
    }
  });

  test("QG-04 删除与停用分别提示目标和后果，取消不写入", async ({ page, goals }) => {
    const main = await goalList(page);
    const dialog = page.getByRole("dialog");
    const writes: string[] = [];
    page.on("request", request => {
      if (request.url().includes("/api/quality-goals/") && ["POST", "DELETE"].includes(request.method())) {
        writes.push(request.method());
      }
    });
    for (const [goal, button, title] of [
      [goals.draft, /删\s*除/, "永久删除此目标草稿？"],
      [goals.active, /停\s*用/, "停用此目标？"],
    ] as const) {
      const row = goalRow(main, goal);
      await control(row, button).click();
      await expect(dialog).toContainText(title);
      await expect(dialog).toContainText(goal.doc_no);
      await control(dialog, /取\s*消/).click();
      await expect(dialog).toBeHidden();
      await expect(control(row, button)).toBeEnabled();
    }
    expect(writes).toEqual([]);
  });

  test("QG-18 Manager 下载正式 Excel，文件能离线复核目标和周期", async ({ page, goals }, info) => {
    const main = await goalList(page);
    const goal = goalRow(main, goals.export);
    await expect(goal).toBeVisible();
    await confirmNovember(goals.export);
    await page.reload();
    const downloadGoal = control(goal, /(?:导出|下载).*(?:Excel|证据)|(?:Excel|证据).*(?:导出|下载)/i);
    await expect(downloadGoal).toBeVisible();
    const [download] = await Promise.all([page.waitForEvent("download"), downloadGoal.click()]);

    expect(download.suggestedFilename()).toMatch(/\.xlsx$/i);
    const workbook = info.outputPath("quality-goal.xlsx");
    await download.saveAs(workbook);
    await info.attach("质量目标证据", { path: workbook });
    const venv = "../backend/.venv/bin/python";
    const python = process.env.E2E_REPORT_PYTHON ?? (existsSync(venv) ? venv : "python3");
    execFileSync(python, [
      "../backend/tests/quality_goal_gates/evidence_workbook_gate.py", workbook,
      "--goal", goals.export.doc_no, "--period", period,
    ]);
  });
});
