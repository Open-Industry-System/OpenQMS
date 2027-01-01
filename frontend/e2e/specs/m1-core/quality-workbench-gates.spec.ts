import { readFile } from "node:fs/promises";
import { expect, test as base, type BrowserContext, type Locator, type Page, type Request, type Response } from "../../fixtures/contrast";

// These IDs are the UUIDv5 fixtures in tests.quality_workbench_gates.seed_browser.
const factory = {
  sz: "66984140-483a-537e-9856-7183ff717ee6",
  nb: "b6825516-7047-57bf-881e-eed35a25060b",
};
const lines = { pv: "WB-E2E-PV", ctrl: "WB-E2E-CTRL", seal: "WB-E2E-SEAL" };
const roleLine = { manager: lines.pv, admin: lines.pv, viewer: lines.ctrl, engineer: lines.pv };
const pvReview = "859b4a72-e766-52b6-ab7c-5434c15d4464";
const sharedReview = "0f87f5c8-81c0-5802-a289-345489531d48";
const taskLabel = "验证 L1120 密封圈整改后的首件检验";
const sharedLabel = "控制组件线 C1125 检验结果已共享";

type Role = keyof typeof roleLine;
type GroupRow = {
  factory_id: string;
  open_capa_count: number;
  product_line_codes?: string[];
};

const test = base.extend<{ role: Role }>({
  role: ["engineer", { option: true }],
  storageState: async ({ role }, use) => use(`e2e/.storage-state/${role}.json`),
  page: async ({ page, role }, use) => {
    await page.addInitScript(({ defaultFactory, line }) => {
      localStorage.setItem("openqms_locale", "zh-CN");
      if (!sessionStorage.getItem("workbench_seed_scope")) {
        localStorage.setItem("current_factory_id", defaultFactory);
        localStorage.setItem("openqms_product_line", line);
        sessionStorage.setItem("workbench_seed_scope", "1");
      }
    }, { defaultFactory: factory.sz, line: roleLine[role] });
    await use(page);
  },
});

function workbench(page: Page) {
  return page.getByRole("main");
}

function section(main: Locator, title: string | RegExp) {
  return main.getByRole("heading", { name: title, exact: typeof title === "string" });
}

function taskSection(main: Locator) {
  return section(main, /^(我的任务|共享任务|团队任务|任务总览)$/);
}

async function openWorkbench(page: Page) {
  await page.goto("/dashboard");
  const main = workbench(page);
  await expect(section(main, /^(质量仪表盘|质量工作台)$/)).toBeVisible();
  return main;
}

async function expectAbove(first: Locator, second: Locator) {
  await expect(first).toBeVisible();
  await expect(second).toBeVisible();
  const firstBox = await first.boundingBox();
  const secondBox = await second.boundingBox();
  expect(firstBox!.y + firstBox!.height).toBeLessThan(secondBox!.y);
}

async function apiGet(page: Page, path: string, params: Record<string, string> = {}) {
  const token = await page.evaluate(() => localStorage.getItem("access_token"));
  expect(token).toBeTruthy();
  return page.request.get(`/api${path}`, { params, headers: { Authorization: `Bearer ${token}` } });
}

async function reviewActions(page: Page, id: string) {
  const response = await apiGet(page, `/management-reviews/${id}/outputs`, { factory_id: factory.sz });
  expect(response.ok(), `评审行动 API 返回 ${response.status()}`).toBe(true);
  return await response.json() as { description: string }[];
}

async function chooseOption(page: Page, selector: Locator, code: string) {
  await selector.click({ timeout: 3500 });
  const popup = page.locator(".ant-select-dropdown:visible");
  await popup.locator(".ant-select-item-option-content").filter({ hasText: code }).click({ timeout: 3500 });
}

async function chooseScope(page: Page, plant: keyof typeof factory, line: string) {
  const factorySelect = page.locator('[data-e2e="factory-switcher"]');
  await chooseOption(page, factorySelect, `WB-E2E-${plant.toUpperCase()}`);
  await expect.poll(() => page.evaluate(() => localStorage.getItem("current_factory_id"))).toBe(factory[plant]);
  const lineSelect = page.locator("header .ant-select").last();
  await chooseOption(page, lineSelect, line);
  await expect.poll(() => page.evaluate(() => [localStorage.getItem("current_factory_id"), localStorage.getItem("openqms_product_line")]))
    .toEqual([factory[plant], line]);
}

function isScopedWidgets(response: Response, factoryId: string, line: string) {
  const url = new URL(response.url());
  return url.pathname === "/api/dashboard/widgets" && url.searchParams.get("factory_id") === factoryId
    && url.searchParams.get("product_line") === line;
}

test.describe("工作台工程师", () => {
  test.use({ role: "engineer" });

  test("WB-01 窄屏先看质量数据，再看我的任务", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const main = await openWorkbench(page);
    await expectAbove(section(main, "质量数据"), taskSection(main));
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
    await page.getByRole("button", { name: "导航菜单" }).click();
    const menu = page.getByRole("dialog");
    await expect(menu.getByRole("menu")).toBeVisible();
    await menu.getByText("质量治理", { exact: true }).click();
    await expect(menu.getByText("管理评审", { exact: true })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(menu).toBeHidden();
    await expect(section(main, "集团质量看板")).toHaveCount(0);
    await expect.poll(() => main.locator(".dashboard-grid").evaluate((grid) => {
      const { left, right, width } = grid.getBoundingClientRect();
      const items = Array.from(grid.querySelectorAll(".react-grid-item"));
      return width >= 240 && items.length > 0 && items.every((item) => {
        const bounds = item.getBoundingClientRect();
        return bounds.left >= left - 1 && bounds.right <= right + 1;
      });
    })).toBe(true);
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
  });

  test("WB-05 异常来料数字沿用时段和厂线回查原记录", async ({ page }) => {
    const period = { date_from: "2026-11-01", date_to: "2026-11-30" };
    // Pin the summary to the fixture month. The app must carry that window into IQC itself.
    await page.route("**/api/dashboard/summary*", route => {
      const url = new URL(route.request().url());
      url.searchParams.set("period_start", period.date_from);
      url.searchParams.set("period_end", period.date_to);
      return route.continue({ url: url.href });
    });
    const main = await openWorkbench(page);
    const seed = await apiGet(page, "/iqc/inspections", {
      factory_id: factory.sz, product_line_code: lines.pv, ...period,
      inspection_result: "rejected",
    });
    expect(seed.ok()).toBe(true);
    expect((await seed.json()).items.map((item: { inspection_no: string }) => item.inspection_no)).toEqual(["IQC-WB-E2E-PV-CURRENT"]);
    const drilldown = main.getByRole("button", { name: /异常来料检验/ })
      .or(main.getByRole("link", { name: /异常来料检验/ }));
    await expect(drilldown, "质量数据应显示可下钻的正式异常来料指标").toBeVisible();
    await drilldown.click();
    await expect(page).toHaveURL(/\/iqc\/inspections/);
    await expect(workbench(page).getByText("IQC-WB-E2E-PV-CURRENT", { exact: true })).toBeVisible();
    await expect(workbench(page).getByText("IQC-WB-E2E-PV-OLDER", { exact: true })).toHaveCount(0);
  });

  test("WB-05 现有超期卡会进入与数字相符的 CAPA 列表", async ({ page }) => {
    const main = await openWorkbench(page);
    const overdue = main.getByRole("button", { name: /超期任务.*当前值 1/ });
    await expect(overdue).toBeVisible();
    const response = page.waitForResponse(result => {
      const url = new URL(result.url());
      return url.pathname === "/api/capa" && url.searchParams.get("overdue") === "true";
    });
    await overdue.click();
    await expect(page).toHaveURL(/\/capa\?overdue=true$/);
    const rows = await response;
    expect(rows.ok()).toBe(true);
    expect((await rows.json()).items.map((row: { document_no: string }) => row.document_no)).toEqual(["8D-WB-E2E-PV"]);
    await expect(workbench(page).getByText("8D-WB-E2E-PV", { exact: true })).toBeVisible();
  });

  test("WB-07 已分配的正式评审行动进入我的任务", async ({ page }) => {
    const main = await openWorkbench(page);
    const actions = await reviewActions(page, pvReview);
    expect(actions.map(item => item.description)).toEqual([taskLabel]);
    await expect(taskSection(main), "工作台应显示当前账号的行动区块").toBeVisible();
    await expect(main.getByText(taskLabel, { exact: true })).toHaveCount(1);
    await expect(main.getByText(sharedLabel, { exact: true })).toHaveCount(0);
  });

  test("WB-14 Engineer 可看普通质量数据且不能直接访问集团 API", async ({ page }) => {
    const main = await openWorkbench(page);
    await expect(main.getByRole("button", { name: /超期任务.*当前值 1/ })).toBeVisible();
    expect((await apiGet(page, "/group/dashboard")).status()).toBe(403);
    await expect(section(main, "集团质量看板")).toHaveCount(0);
  });
});

test.describe("工作台查看者", () => {
  test.use({ role: "viewer" });

  test("WB-13 共享结果只来自 Viewer 授权产品线", async ({ page }) => {
    const main = await openWorkbench(page);
    const shared = await apiGet(page, "/dashboard/tasks", {
      view: "shared", factory_id: factory.sz, product_line: lines.ctrl,
    });
    expect(shared.ok(), "Viewer 可通过正式共享入口读取核准摘要").toBe(true);
    expect((await shared.json()).items.map((item: { summary: string }) => item.summary)).toEqual([sharedLabel]);
    expect(await reviewActions(page, sharedReview)).toEqual([]);
    const outsideScope = await apiGet(page, `/management-reviews/${pvReview}/outputs`, { factory_id: factory.sz });
    await expect.soft([403, 404], "苏州控制组件线 Viewer 不能直接读取苏州泵阀线行动").toContain(outsideScope.status());
    await expect(taskSection(main)).toBeVisible();
    await expect(main.getByText(sharedLabel, { exact: true })).toBeVisible();
    await expect(main.getByText(taskLabel, { exact: true })).toHaveCount(0);
  });

  test("WB-14 Viewer 的集团请求被拒绝，普通工作台继续可用", async ({ page }) => {
    const main = await openWorkbench(page);
    await expect(main.getByRole("button", { name: /超期任务.*当前值 0/ })).toBeVisible();
    expect((await apiGet(page, "/group/dashboard")).status()).toBe(403);
    await expect(section(main, "集团质量看板")).toHaveCount(0);
  });
});

test.describe("工作台管理者", () => {
  test.use({ role: "manager" });

  test("WB-01 WB-14 桌面工作台把集团质量放在我的任务下面", async ({ page }) => {
    const main = await openWorkbench(page);
    expect((await apiGet(page, "/group/dashboard")).ok()).toBe(true);
    await expectAbove(section(main, "质量数据"), taskSection(main));
    await expectAbove(taskSection(main), section(main, "集团质量看板"));
    await expect(section(main, /^(业务模块|可见质量记录)$/)).toHaveCount(0);
  });

  test("WB-02 切到宁波密封件产品线后，质量指标按新厂线重算", async ({ page }) => {
    const main = await openWorkbench(page);
    await expect(main.getByRole("button", { name: /超期任务.*当前值 1/ })).toBeVisible();
    const [result] = await Promise.all([
      page.waitForResponse(result => isScopedWidgets(result, factory.nb, lines.seal), { timeout: 9000 }),
      chooseScope(page, "nb", lines.seal),
    ]);
    expect(result.ok()).toBe(true);
    expect((await result.json()).kpi?.overdue_tasks).toBe(0);
    await expect(main.getByRole("button", { name: /超期任务.*当前值 0/ })).toBeVisible();
  });

  test("WB-15 宁波与苏州汇总对 Manager 排除同厂未授权产品线", async ({ page }) => {
    await openWorkbench(page);
    const response = await apiGet(page, "/group/dashboard");
    expect(response.ok()).toBe(true);
    const rows: GroupRow[] = (await response.json()).factories;
    expect(rows.map(row => row.factory_id).sort()).toEqual([factory.nb, factory.sz].sort());
    const suzhou = rows.find(row => row.factory_id === factory.sz)!;
    expect(suzhou.open_capa_count, "授权为苏州泵阀线，控制组件线的开放 8D 不能计入").toBe(1);
    expect(suzhou.product_line_codes).toEqual([lines.pv]);
  });

  test("WB-17 工作台可下钻集团苏州行并查看授权原单", async ({ page }) => {
    const main = await openWorkbench(page);
    const group = section(main, "集团质量看板");
    await expect(group).toBeVisible();
    const drilldown = main.getByRole("button", { name: /查看.*苏州.*明细/ })
      .or(main.getByRole("link", { name: /查看.*苏州.*明细/ }));
    await drilldown.click();
    const details = main.getByRole("region", { name: /查看.*苏州.*明细/ });
    const authorizedRecord = details.getByRole("link", { name: "8D-WB-E2E-PV", exact: true });
    await expect(authorizedRecord).toBeVisible();
    await expect(main.getByText("8D-WB-E2E-CTRL", { exact: true })).toHaveCount(0);
    await authorizedRecord.click();
    await expect(page).toHaveURL(/\/capa\/[0-9a-f-]{36}$/i);
  });

  test("WB-19 较晚返回的苏州真实数据不会覆盖已选宁波", async ({ page }) => {
    const main = await openWorkbench(page);
    const [previous] = await Promise.all([
      page.waitForResponse(result => isScopedWidgets(result, factory.nb, lines.seal), { timeout: 9000 }),
      chooseScope(page, "nb", lines.seal),
    ]);
    expect(previous.ok()).toBe(true);
    await expect(main.getByRole("button", { name: /超期任务.*当前值 0/ })).toBeVisible();

    let releaseSuzhou = () => {};
    const hold = new Promise<void>(resolve => { releaseSuzhou = resolve; });
    let heldRequest: Request | undefined;
    let oldResponse: Response | undefined;
    let oldFailure: string | undefined;
    const captureResponse = (response: Response) => {
      if (response.request() === heldRequest) oldResponse = response;
    };
    const captureFailure = (request: Request) => {
      if (request === heldRequest) oldFailure = request.failure()?.errorText;
    };
    page.on("response", captureResponse);
    page.on("requestfailed", captureFailure);
    await page.route("**/api/dashboard/widgets?*", async route => {
      const url = new URL(route.request().url());
      if (url.searchParams.get("factory_id") === factory.sz && url.searchParams.get("product_line") === lines.pv) {
        heldRequest = route.request();
        await hold;
      }
      if (!oldFailure || route.request() !== heldRequest) await route.continue();
    });
    try {
      await chooseScope(page, "sz", lines.pv);
      await expect.poll(() => Boolean(heldRequest)).toBe(true);
      const [latest] = await Promise.all([
        page.waitForResponse(result => isScopedWidgets(result, factory.nb, lines.seal), { timeout: 9000 }),
        chooseScope(page, "nb", lines.seal),
      ]);
      expect((await latest.json()).kpi?.overdue_tasks).toBe(0);
      await expect(main.getByRole("button", { name: /超期任务.*当前值 0/ })).toBeVisible();
    } finally {
      releaseSuzhou();
    }
    await expect.poll(() => Boolean(oldResponse || oldFailure)).toBe(true);
    if (oldResponse) {
      expect((await oldResponse.json()).kpi?.overdue_tasks).toBe(1);
    } else {
      expect(oldFailure).toMatch(/aborted|cancelled|canceled/i);
    }
    // Let the XHR handlers and React complete a render before inspecting the new scope again.
    await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    await expect(main.getByRole("button", { name: /超期任务.*当前值 0/ })).toBeVisible();
    page.off("response", captureResponse);
    page.off("requestfailed", captureFailure);
  });

  test("WB-19 集团接口失败时工作台仍呈现质量数据和我的任务", async ({ page }) => {
    let intercepted = false;
    await page.route("**/api/group/dashboard*", async route => {
      intercepted = true;
      await route.abort("failed");
    });
    const main = await openWorkbench(page);
    await expect(main.getByRole("button", { name: /超期任务.*当前值 1/ })).toBeVisible();
    await expect.poll(() => intercepted, { message: "应在工作台实发集团统计请求", timeout: 3500 }).toBe(true);
    await expect(taskSection(main)).toBeVisible();
    await expect(main.getByText(/集团.*(?:失败|查不到)|数据.*待确认/)).toBeVisible();
  });
});

test.describe("工作台管理员", () => {
  test.use({ role: "admin" });

  test("WB-01 编辑布局时组件库不被网格遮挡，取消后还原", async ({ page }) => {
    await page.setViewportSize({ width: 1024, height: 768 });
    const main = await openWorkbench(page);
    const widgets = main.locator(".dashboard-grid .react-grid-item");
    await expect(widgets.first()).toBeVisible();
    const original = await widgets.count();
    await main.getByRole("button", { name: "编辑布局" }).click();
    const add = main.getByRole("button", { name: /待办事项$/ });
    await expect(add).toBeInViewport({ ratio: 1 });
    await expect.poll(() => page.evaluate(() => window.checkLayout())).toEqual([]);
    await add.click();
    await expect(widgets).toHaveCount(original + 1);
    await main.getByRole("button", { name: /取\s*消/ }).click();
    await expect(widgets).toHaveCount(original);
    await expect(add).toBeHidden();
  });

  for (const action of ["完成", "恢复默认"]) {
    test(`WB-01 ${action}双击只保存一次，区分写入与刷新失败`, async ({ page }) => {
      const main = await openWorkbench(page);
      await main.getByRole("button", { name: "编辑布局" }).click();
      const button = main.getByRole("button", { name: action });
      let writes = 0;
      let release!: () => void;
      const pending = new Promise<void>(resolve => { release = resolve; });
      await page.route("**/api/dashboard/layout*", async route => {
        if (route.request().method() !== "PUT") return route.continue();
        writes++;
        await pending;
        if (action === "完成" && writes === 1) return route.fulfill({ status: 500, json: {} });
        await route.continue();
      });
      if (action === "恢复默认") {
        await page.route("**/api/dashboard/widgets*", route => route.fulfill({ status: 500, json: {} }));
      }
      try {
        await button.dblclick();
        await expect.poll(() => writes).toBe(1);
        await expect(button).toBeDisabled();
        await expect(main.getByRole("button", { name: /取\s*消/ })).toBeDisabled();
      } finally {
        release();
      }
      if (action === "完成") {
        await expect(page.getByText("保存失败", { exact: true })).toBeVisible();
        await button.click();
        await expect(page.getByText("布局已保存")).toBeVisible();
        await expect(main.getByRole("button", { name: "编辑布局" })).toBeEnabled();
        expect(writes).toBe(2);
      } else {
        await expect(page.getByText("已恢复默认布局")).toBeVisible();
        await expect(page.getByText("仪表盘加载失败")).toBeVisible();
        await expect(page.getByText("恢复失败", { exact: true })).toHaveCount(0);
        expect(writes).toBe(1);
      }
    });
  }

  test("WB-01 窄屏编辑布局时只横向滚动网格", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const main = await openWorkbench(page);
    await main.getByRole("button", { name: /编辑布局$/ }).click();
    const editor = main.getByRole("region", { name: "编辑布局" });
    await expect(editor).toBeVisible();
    await expect(editor.getByTitle("拖动组件").first()).toBeVisible();
    await expect.poll(() => editor.evaluate((element) => element.scrollWidth > element.clientWidth)).toBe(true);
    await editor.hover();
    await page.mouse.wheel(260, 0);
    await expect.poll(() => editor.evaluate((element) => element.scrollLeft)).toBeGreaterThan(0);
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
    await main.getByRole("button", { name: /取\s*消$/ }).click();
    await expect(editor).toHaveCount(0);
    await expect(section(main, "质量数据")).toBeVisible();
  });

  test("WB-15 Admin 的同厂汇总可看到两条苏州授权产品线", async ({ page }) => {
    await openWorkbench(page);
    const response = await apiGet(page, "/group/dashboard");
    expect(response.ok()).toBe(true);
    const rows: GroupRow[] = (await response.json()).factories;
    expect(rows.find(row => row.factory_id === factory.sz)?.open_capa_count).toBe(2);
    expect(rows.find(row => row.factory_id === factory.nb)?.open_capa_count).toBe(1);
  });

  test("WB-18 同一浏览器从 Admin 切到 Viewer 后旧厂线与集团权限失效", async ({ page }) => {
    await openWorkbench(page);
    expect((await apiGet(page, "/group/dashboard")).ok()).toBe(true);
    const viewer = JSON.parse(await readFile("e2e/.storage-state/viewer.json", "utf8")) as
      Awaited<ReturnType<BrowserContext["storageState"]>>;
    const storage = viewer.origins.find(origin => origin.origin === new URL(page.url()).origin)?.localStorage ?? [];
    const access = storage.find(entry => entry.name === "access_token");
    expect(Boolean(access?.value)).toBe(true);
    expect(storage.some(entry => entry.name === "refresh_token")).toBe(false);
    const cookies = viewer.cookies.filter(cookie => cookie.name.startsWith("oq_refresh_"));
    expect(cookies.length).toBe(1);
    expect(cookies[0].httpOnly).toBe(true);
    expect(cookies[0].path).toBe("/api/auth");
    expect(cookies[0].sameSite).toBe("Strict");
    // Switch the session through the browser context. Keep the stale admin line for the scope check.
    await page.context().clearCookies();
    await page.context().addCookies(cookies);
    await page.evaluate(({ token, obsoleteLine }) => {
      localStorage.setItem("access_token", token);
      localStorage.setItem("openqms_product_line", obsoleteLine);
    }, { token: access!.value, obsoleteLine: lines.pv });
    await page.reload();
    await expect(section(workbench(page), /^(质量仪表盘|质量工作台)$/)).toBeVisible();
    const current = await apiGet(page, "/auth/me");
    expect(current.ok()).toBe(true);
    expect((await current.json()).username).toBe("viewer");
    expect((await apiGet(page, "/group/dashboard")).status()).toBe(403);
    await expect.poll(() => page.evaluate(() => localStorage.getItem("openqms_product_line"))).not.toBe(lines.pv);
    await expect(section(workbench(page), "集团质量看板")).toHaveCount(0);
  });
});
