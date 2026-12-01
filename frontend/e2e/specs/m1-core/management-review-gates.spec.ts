import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync } from "node:fs";
import { expect, test as base, type Locator, type Page } from "@playwright/test";
import { getSeedState } from "../../fixtures/seed-state";
import { dfmeaSession as seededSession } from "../../helpers/dfmea-session";

const lineCode = "DC-DC-100-E2E";
const reviewPrefix = "MR-E2E-PV42";
const openAction = "验证 L1120 密封圈整改后的首件检验";
const otherAction = "审定 PV-42 测量工位新增资源";
const suites = ["closed", "draft", "ready", "incomplete", "sign", "other"] as const;

type ReviewRef = {
  review_id: string;
  doc_no: string;
};

type Action = { description: string; status: string; due_date: string };
type Reviews = Record<typeof suites[number], ReviewRef>;

function fixtureReference(key: typeof suites[number]): ReviewRef {
  // Match the UUIDv5 URL-namespace fixture in tests.management_review_gates.seed_browser.
  const namespace = Buffer.from("6ba7b8119dad11d180b400c04fd430c8", "hex");
  const suffix = key.toUpperCase();
  const bytes = createHash("sha1").update(namespace).update(`openqms/e2e/${reviewPrefix}/${suffix}`).digest();
  bytes[6] = (bytes[6] & 0x0f) | 0x50;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const id = bytes.subarray(0, 16).toString("hex");
  const reviewId = `${id.slice(0, 8)}-${id.slice(8, 12)}-${id.slice(12, 16)}-${id.slice(16, 20)}-${id.slice(20)}`;
  return { review_id: reviewId, doc_no: `${reviewPrefix}-${suffix}` };
}

const test = base.extend<{ reviews: Reviews; factoryId: string }>({
  factoryId: async ({}, use) => {
    const { product_lines } = await getSeedState();
    const line = product_lines.find(item => item.code === lineCode);
    if (!line) throw new Error(`缺少管理评审验收产品线 ${lineCode}`);
    await use(line.factory_id);
  },
  reviews: async ({ page, factoryId }, use) => {
    const reviews = Object.fromEntries(suites.map(key => [key, fixtureReference(key)])) as Reviews;
    await page.addInitScript(({ factory, line }) => {
      localStorage.setItem("openqms_locale", "zh-CN");
      localStorage.setItem("current_factory_id", factory);
      localStorage.setItem("openqms_product_line", line);
    }, { factory: factoryId, line: lineCode });
    await use(reviews);
  },
});

function control(scope: Locator, label: string | RegExp) {
  return scope.getByRole("button", { name: label }).or(scope.getByRole("link", { name: label }));
}

function reviewRow(main: Locator, review: ReviewRef) {
  return main.getByRole("row").filter({ hasText: review.doc_no });
}

function actionRow(main: Locator, description: string) {
  return main.getByRole("row").filter({ hasText: description });
}

async function openList(page: Page) {
  const [response] = await Promise.all([
    page.waitForResponse(result => result.request().method() === "GET"
      && new URL(result.url()).pathname === "/api/management-reviews"),
    page.goto("/management-reviews"),
  ]);
  expect(response.ok(), `管理评审列表返回 ${response.status()}`).toBe(true);
  const main = page.getByRole("main");
  await expect(main.getByRole("heading", { level: 1, name: "管理评审" })).toBeVisible();
  return main;
}

async function openReview(page: Page, review: ReviewRef) {
  const [response] = await Promise.all([
    page.waitForResponse(result => result.request().method() === "GET"
      && new URL(result.url()).pathname === `/api/management-reviews/${review.review_id}`),
    page.goto(`/management-reviews/${review.review_id}`),
  ]);
  expect(response.ok(), `管理评审 ${review.doc_no} 详情返回 ${response.status()}`).toBe(true);
  const main = page.getByRole("main");
  await expect(main.getByRole("heading", { level: 1, name: "管理评审详情" })).toBeVisible();
  await expect(main.getByText(review.doc_no, { exact: true })).toBeVisible();
  return main;
}

async function sessionGet(page: Page, path: string, factoryId: string, params: Record<string, string> = {}) {
  const token = await page.evaluate(() => localStorage.getItem("access_token"));
  expect(token).toBeTruthy();
  return page.request.get(`/api/management-reviews${path}`, {
    params: { factory_id: factoryId, ...params },
    headers: { Authorization: `Bearer ${token}` },
  });
}

async function runTransition(page: Page, review: ReviewRef, action: string, button: Locator) {
  const [response] = await Promise.all([
    page.waitForResponse(result => result.request().method() === "POST"
      && new URL(result.url()).pathname === `/api/management-reviews/${review.review_id}/${action}`),
    button.click(),
  ]);
  return response;
}

test.describe("管理评审管理员", () => {
  test.use({ storageState: "e2e/.storage-state/admin.json" });

  test("MR-19 Admin 可查看同厂另一条线的正式评审", async ({ page, reviews }) => {
    const main = await openReview(page, reviews.other);
    await expect(main.getByText("MR-E2E-OTHER-LINE", { exact: true })).toBeVisible();
    await expect(main.getByText("已关闭", { exact: true })).toBeVisible();
  });
});

test.describe("管理评审只读视角", () => {
  test.use({ storageState: "e2e/.storage-state/viewer.json" });

  test("MR-19 Viewer 能找到已共享评审，且没有定稿或更正入口", async ({ page, reviews }) => {
    const list = await openList(page);
    await expect(reviewRow(list, reviews.closed)).toBeVisible();
    await expect(control(list, "新建评审")).toHaveCount(0);
    const main = await openReview(page, reviews.closed);
    await expect(main.getByText("已定稿", { exact: true })).toBeVisible();
    await expect(control(main, /定稿归档|重新打开编辑|关闭评审|添加措施/)).toHaveCount(0);
  });

  test("MR-19 Viewer 不能列出评审草稿或读取已共享评审的内部纪要", async ({ page, reviews, factoryId }) => {
    const list = await openList(page);
    await expect(reviewRow(list, reviews.closed)).toBeVisible();
    const [shared, draft] = await Promise.all([
      sessionGet(page, `/${reviews.closed.review_id}`, factoryId),
      sessionGet(page, `/${reviews.draft.review_id}`, factoryId),
    ]);
    expect(shared.ok()).toBe(true);
    const payload = await shared.json();
    await expect.soft(reviewRow(list, reviews.draft)).toHaveCount(0);
    expect.soft([403, 404]).toContain(draft.status());
    expect(payload.meeting_minutes ?? "").not.toContain("PV-42 供应商费率仅供评审小组使用");
  });

  test("MR-19 同厂未授权产品线不能从列表或直接接口读取", async ({ page, reviews, factoryId }) => {
    await page.goto("/dashboard");
    const owned = await sessionGet(page, `/${reviews.closed.review_id}/outputs`, factoryId);
    expect(owned.ok()).toBe(true);
    const inaccessible = await sessionGet(page, `/${reviews.other.review_id}/outputs`, factoryId);
    expect.soft([403, 404]).toContain(inaccessible.status());
    const list = await openList(page);
    await expect(reviewRow(list, reviews.closed)).toBeVisible();
    await expect(reviewRow(list, reviews.other)).toHaveCount(0);
    expect((await sessionGet(page, `/${reviews.closed.review_id}`, factoryId)).ok()).toBe(true);
    const blockedDetail = await sessionGet(page, `/${reviews.other.review_id}`, factoryId);
    expect([403, 404]).toContain(blockedDetail.status());
  });
});

test.describe("管理评审行动负责人", () => {
  test.use({ storageState: "e2e/.storage-state/engineer.json" });

  test("MR-14 定稿后的执行中行动在本人我的任务中只出现一次", async ({ page, reviews }) => {
    const manager = await seededSession("manager");
    const [{ data: actions }, { data: history }] = await Promise.all([
      manager.get<Action[]>(`/management-reviews/${reviews.closed.review_id}/outputs`),
      manager.get<{ finalized_at: string | null }[]>(`/management-reviews/${reviews.closed.review_id}/report/versions`),
    ]);
    expect(history.some(version => version.finalized_at)).toBe(true);
    expect(actions).toEqual(expect.arrayContaining([
      expect.objectContaining({ description: openAction, status: "in_progress", due_date: "2026-12-18" }),
      expect.objectContaining({ description: otherAction, status: "pending" }),
    ]));
    await page.goto("/dashboard");
    const main = page.getByRole("main");
    await expect(main.getByRole("heading", { level: 1, name: /质量工作台|质量仪表盘/ })).toBeVisible();
    const tasks = main.getByRole("region", { name: "我的任务" }).or(main.locator(".qf-card").filter({
      has: page.getByRole("heading", { name: "我的任务", exact: true }),
    }));
    await expect(tasks).toBeVisible();
    await expect(control(tasks, openAction)).toHaveCount(1);
    await expect(control(tasks, otherAction)).toHaveCount(0);
    await control(tasks, openAction).click();
    await expect(page.getByText(reviews.closed.doc_no, { exact: true }).first()).toBeVisible();
    await expect(page.getByText(/2026-12-18/).first()).toBeVisible();
  });

  test("MR-19 Engineer 不可执行他人的行动或定稿评审", async ({ page, reviews }) => {
    const main = await openReview(page, reviews.sign);
    await expect(actionRow(main, openAction)).toBeVisible();
    await expect(control(main, /关闭评审|定稿归档/)).toHaveCount(0);
    await expect(control(actionRow(main, otherAction), /^(开始|完成|验证|删除)$/)).toHaveCount(0);
  });
});

test.describe("管理评审主持人", () => {
  test.use({ storageState: "e2e/.storage-state/manager.json" });

  test("MR-09 数据已汇总后，主持人开始评审并能重新读取状态", async ({ page, reviews }) => {
    const main = await openReview(page, reviews.ready);
    await expect(main.getByText("数据已汇总", { exact: true })).toBeVisible();
    const response = await runTransition(page, reviews.ready, "start-review", control(main, "开始评审"));
    expect(response.ok()).toBe(true);
    expect((await response.json()).status).toBe("in_review");
    await expect(main.getByText("评审中", { exact: true })).toBeVisible();
    await page.reload();
    await expect(main.getByText("评审中", { exact: true })).toBeVisible();
  });

  test("MR-04 MR-05 材料中的 96% 能追到原始批次并显示统计截止时间", async ({ page, reviews }) => {
    const main = await openReview(page, reviews.closed);
    const summary = main.locator(".qf-card").filter({ has: page.getByRole("heading", { name: "评审输入数据包", exact: true }) });
    await control(summary, /质量目标实现程度/).click();
    await expect(summary.getByText("96%", { exact: true })).toBeVisible();
    await expect(summary.getByText("QG-2026-014", { exact: true })).toBeVisible();
    await expect(summary.getByText(/2026-11-30.*23:59/)).toBeVisible();
    const drilldown = control(summary, /查看原始记录|查看来源|查看明细|复算依据/);
    await expect(drilldown).toBeVisible();
    await drilldown.click();
    const details = page.getByRole("dialog").or(main.getByRole("region", { name: /来源|原始记录|明细/ }));
    await expect(details.getByText(/48\s*[/／]\s*50/).first()).toBeVisible();
    await expect(details.getByText(/L1120/).first()).toBeVisible();
  });

  test("MR-06 MR-10 关键数据缺失时，有会议纪要也不能关闭评审", async ({ page, reviews, factoryId }) => {
    const main = await openReview(page, reviews.incomplete);
    await expect(main.getByText("评审中", { exact: true })).toBeVisible();
    const close = control(main, "关闭评审");
    if (await close.isVisible() && await close.isEnabled()) {
      const response = await runTransition(page, reviews.incomplete, "close", close);
      expect([400, 409, 422]).toContain(response.status());
    }
    const manager = await seededSession("manager");
    const { data } = await manager.get<{ status: string }>(`/management-reviews/${reviews.incomplete.review_id}`, { params: { factory_id: factoryId } });
    expect(data.status).toBe("in_review");
  });

  test("MR-13 MR-16 主持人定稿并关闭评审后，L1120 行动继续执行", async ({ page, reviews, factoryId }) => {
    const main = await openReview(page, reviews.sign);
    const ongoing = actionRow(main, openAction);
    await expect(ongoing.getByText("进行中", { exact: true })).toBeVisible();
    const signed = await runTransition(page, reviews.sign, "report/finalize", control(main, "定稿归档"));
    expect(signed.ok()).toBe(true);
    const version = await signed.json();
    const manager = await seededSession("manager");
    const { data: identity } = await manager.get<{ user_id: string }>("/auth/me");
    expect(version.finalized_by).toBe(identity.user_id);
    expect(version.finalized_at).toBeTruthy();
    await expect(main.getByText("已定稿", { exact: true })).toBeVisible();
    const closed = await runTransition(page, reviews.sign, "close", control(main, "关闭评审"));
    expect(closed.ok()).toBe(true);
    await expect(main.getByText("已关闭", { exact: true })).toBeVisible();
    const { data: outputs } = await manager.get<Action[]>(`/management-reviews/${reviews.sign.review_id}/outputs`, {
      params: { factory_id: factoryId },
    });
    expect(outputs).toEqual(expect.arrayContaining([expect.objectContaining({ description: openAction, status: "in_progress" })]));
    await expect(ongoing.getByText("进行中", { exact: true })).toBeVisible();
  });

  test("MR-17 MR-18 历史响应保留旧材料，当前正式 Markdown 可阅读", async ({ page, reviews, factoryId }) => {
    await page.goto("/dashboard");
    await expect(page.getByRole("main").getByRole("heading", { level: 1, name: /质量工作台|质量仪表盘/ })).toBeVisible();
    const path = `/${reviews.closed.review_id}/report`;
    const history = await sessionGet(page, `${path}/versions`, factoryId);
    expect(history.ok()).toBe(true);
    const versions: { version_no: number; report_id: string; finalized_at: string | null }[] = await history.json();
    expect(versions.map(version => version.version_no)).toEqual([2, 1]);
    const previous = versions.find(version => version.version_no === 1)!;
    expect(previous.finalized_at).toBeTruthy();
    const original = await sessionGet(page, `${path}/versions/${previous.report_id}`, factoryId);
    expect(original.ok()).toBe(true);
    expect(JSON.stringify(await original.json())).toContain("夜班待补审，重大项 IA-F01 待验证");

    const exported = await sessionGet(page, `${path}/export`, factoryId);
    expect(exported.ok()).toBe(true);
    const { markdown } = await exported.json();
    expect(markdown).toContain("# 管理评审报告");
    expect(markdown).toContain("48/50 = 96%");
    expect(markdown).toContain("5,000 PPM");
    expect(markdown).toContain("夜班后续验证记录已补充");
  });

  test("MR-18 下载已签历史版 Excel 后可按所选版本离线复核", async ({ page, reviews, factoryId }, info) => {
    await page.goto("/dashboard");
    const probe = await sessionGet(page, `/${reviews.closed.review_id}/report/export`, factoryId, { format: "xlsx", version_no: "1" });
    expect(probe.ok()).toBe(true);
    expect(probe.headers()["content-type"]).toContain("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet");
    const main = await openReview(page, reviews.closed);
    await expect(main.getByText("已定稿", { exact: true })).toBeVisible();
    await main.getByText("v1", { exact: true }).click();
    await expect(main.getByText(/正在预览历史版本 v1/)).toBeVisible();
    const excel = control(main, /(?:导出|下载).*(?:Excel|证据包)|(?:Excel|证据包).*(?:导出|下载)/i);
    await expect(excel).toBeVisible();
    const [download] = await Promise.all([page.waitForEvent("download"), excel.click()]);
    expect(download.suggestedFilename()).toMatch(/\.xlsx$/i);
    const evidence = info.outputPath("management-review-v1.xlsx");
    await download.saveAs(evidence);
    await info.attach("管理评审证据包", { path: evidence });
    const venv = "../backend/.venv/bin/python";
    const python = process.env.E2E_REPORT_PYTHON ?? (existsSync(venv) ? venv : "python3");
    execFileSync(python, [
      "../backend/tests/management_review_gates/evidence_workbook_gate.py", evidence,
      "--review", reviews.closed.doc_no, "--version", "1",
    ]);
  });
});
