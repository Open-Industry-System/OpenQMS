import { expect, test as base, type APIResponse, type Locator, type Page } from "../../fixtures/contrast";
import { accountPassword, getSeedState } from "../../fixtures/seed-state";

// Fixture identifiers match tests.account_access_gates.seed_browser and its workbench data.
const suzhou = "66984140-483a-537e-9856-7183ff717ee6";
const ningbo = "b6825516-7047-57bf-881e-eed35a25060b";
const line = { pv: "WB-E2E-PV", ctrl: "WB-E2E-CTRL", seal: "WB-E2E-SEAL" };
const ningboCode = "WB-E2E-NB";
const inspection = {
  pv: { id: "326b45a1-3922-56a4-aa07-563ee5883826", no: "IQC-WB-E2E-PV-CURRENT" },
  ctrl: { id: "641d75fb-9568-56fe-90dd-54a2112c7d5d", no: "IQC-WB-E2E-CTRL-CURRENT" },
  seal: { id: "3104233d-d430-57d0-b3ac-07545705c1b9", no: "IQC-WB-E2E-SEAL-CURRENT" },
};
const closedAccess = [403, 404];
const title = /^(质量仪表盘|质量工作台)$/;
const timeout = 4000;

type Role = "admin" | "groupadmin" | "manager" | "engineer" | "viewer";
type Account = {
  user_id: string;
  username: string;
  role_key: string;
  product_lines: { product_line_code: string }[];
  factory_scope: { accessible_factory_ids: string[] | null; default_factory_id: string | null };
  permissions: Record<string, number>;
  display_name: string | null;
};

const test = base.extend<{ role: Role }>({
  role: ["admin", { option: true }],
  storageState: async ({ role }, use) => use(`e2e/.storage-state/${role}.json`),
  page: async ({ page }, use) => {
    await page.addInitScript(() => localStorage.setItem("openqms_locale", "zh-CN"));
    await use(page);
  },
});

function lineSelector(page: Page) {
  return page.locator("header .ant-select").last();
}

function factorySelector(page: Page) {
  return page.locator('[data-e2e="factory-switcher"]');
}

function adminRow(page: Page, username: string) {
  return page.getByRole("row", { name: new RegExp(`^${username}(?: |$)`) });
}

async function dashboard(page: Page) {
  await page.goto("/dashboard");
  await expect(page.getByRole("heading", { name: title })).toBeVisible();
}

async function openEdit(page: Page, username: string) {
  await page.goto("/admin/users");
  await expect(page.getByRole("heading", { name: "用户管理", exact: true })).toBeVisible();
  return openEditDialog(page, username);
}

async function openEditDialog(page: Page, username: string) {
  await adminRow(page, username).getByRole("button", { name: /编辑$/ }).click();
  const dialog = page.getByRole("dialog", { name: "编辑用户" });
  await expect(dialog).toBeVisible();
  // The zoom preparation frame has no transform but is still transparent.
  // Opening Select early anchors its portal to the scaled dialog.
  await expect(dialog).toHaveCSS("opacity", "1");
  await expect(dialog).toHaveCSS("transform", "none");
  return dialog;
}

async function login(page: Page, username: string, fixture = username) {
  await expect(page).toHaveURL(/\/login$/);
  await page.getByPlaceholder(/用户名|username/i).fill(username);
  await page.getByPlaceholder(/密码|password/i).fill(await accountPassword(fixture));
  await page.getByRole("button", { name: /登\s*录|login/i }).click();
  await expect(page).toHaveURL(/\/dashboard$/);
  await expect(page.getByRole("heading", { name: title })).toBeVisible();
}

async function authHeaders(page: Page) {
  const token = await page.evaluate(() => localStorage.getItem("access_token"));
  expect(Boolean(token), "浏览器已使用目标账号登录").toBe(true);
  return { Authorization: `Bearer ${token}` };
}

async function apiGet(page: Page, path: string, params?: Record<string, string>) {
  return page.request.get(`/api${path}`, { headers: await authHeaders(page), params });
}

async function read<T>(response: APIResponse): Promise<T> {
  expect(response.ok(), `${new URL(response.url()).pathname} 返回 ${response.status()}`).toBe(true);
  return await response.json() as T;
}

async function me(page: Page) {
  return await read<Account>(await apiGet(page, "/auth/me"));
}

function grants(account: Account) {
  return account.product_lines.map(item => item.product_line_code).sort();
}

async function options(page: Page, selector: Locator) {
  await selector.click();
  const dropdown = page.locator(".ant-select-dropdown:visible:not(.ant-slide-up-leave)");
  await expect(dropdown).toBeVisible();
  return dropdown;
}

function option(dropdown: Locator, text: string) {
  return dropdown.locator(".ant-select-item-option-content").filter({ hasText: text });
}

async function chooseOption(page: Page, selector: Locator, text: string) {
  await option(await options(page, selector), text).click({ timeout });
}

function formSelect(dialog: Locator, label: string | RegExp) {
  const name = typeof label === "string" ? new RegExp(`${label}$`) : label;
  return dialog.getByRole("combobox", { name });
}

function lineGrantControl(dialog: Locator) {
  return formSelect(dialog, /可访问产品线|授权产品线|产品线授权/);
}

async function saveEdit(page: Page, dialog: Locator) {
  const [saved] = await Promise.all([
    page.waitForResponse(response =>
      new URL(response.url()).pathname.startsWith("/api/auth/users/") && response.request().method() === "PATCH"),
    dialog.getByRole("button", { name: /确\s*定|保\s*存/ }).click(),
  ]);
  expect(saved.ok(), `用户管理保存返回 ${saved.status()}`).toBe(true);
  await expect(dialog).toBeHidden();
  return await saved.json() as Account;
}

async function closePicker(dialog: Locator) {
  await dialog.getByText("编辑用户", { exact: true }).click();
  await expect(dialog.page().locator(".ant-select-dropdown:visible")).toHaveCount(0);
}

async function removeFactory(dialog: Locator, code: string) {
  const activeFactory = dialog.locator(".ant-select-selection-item").filter({ hasText: code });
  await expect(activeFactory).toBeVisible();
  await activeFactory.locator(".ant-select-selection-item-remove").click();
  await closePicker(dialog);
}

async function inspectList(page: Page, factoryId: string) {
  const result = await apiGet(page, "/iqc/inspections", { factory_id: factoryId });
  return read<{ items: { inspection_no: string }[]; total: number }>(result);
}

async function inspectDetail(page: Page, id: string, factoryId: string) {
  return apiGet(page, `/iqc/inspections/${id}`, { factory_id: factoryId });
}

test.describe("手机端导航", () => {
  test.use({ role: "viewer", viewport: { width: 390, height: 700 }, isMobile: true, hasTouch: true });

  test("窄屏使用抽屉导航并保留产品线和账号菜单", async ({ page }) => {
    await dashboard(page);
    await expect(page.getByRole("heading", { name: title })).toBeInViewport();
    await expect(lineSelector(page)).toBeInViewport();

    const navigation = page.getByRole("button", { name: "导航菜单" });
    await expect(navigation).toHaveAttribute("aria-expanded", "false");
    await navigation.tap();
    const menu = page.getByRole("dialog", { name: "导航菜单" });
    await expect(menu).toBeVisible();
    await menu.locator('[data-e2e="menu-grp:planning"]').tap();
    await menu.locator('[data-e2e="menu-fmea"]').tap();
    await expect(page).toHaveURL(/\/fmea$/);
    await expect(menu).toBeHidden();
    await expect(navigation).toHaveAttribute("aria-expanded", "false");

    for (const width of [390, 375, 320]) {
      await page.setViewportSize({ width, height: 640 });
      await expect(page.getByRole("heading", { name: /FMEA 管理/ })).toBeInViewport();
      await expect(lineSelector(page)).toBeInViewport();
      await expect.poll(() => page.evaluate(() =>
        document.documentElement.scrollWidth - document.documentElement.clientWidth,
      )).toBeLessThanOrEqual(1);
      const assistant = page.getByRole("button", { name: "AI 助手", exact: true });
      await expect(assistant).toBeInViewport({ ratio: 1 });
      const size = await assistant.evaluate(button => ({ width: button.clientWidth, height: button.clientHeight }));
      await assistant.tap({ trial: true, position: { x: size.width - 8, y: size.height / 2 } });
      await assistant.tap({ trial: true, position: { x: 8, y: size.height / 2 } });
      await navigation.tap({ trial: true });
      await page.getByRole("button", { name: "账号菜单" }).tap({ trial: true });
    }
    await page.getByRole("button", { name: "账号菜单" }).tap();
    await expect(page.getByRole("menuitem", { name: "我的权限" })).toBeVisible();
    await expect(page.getByRole("menuitem", { name: "退出登录" })).toBeVisible();
  });
});

test("AUTH-01 业务模块下方从系统设置打开用户管理并编辑范围", async ({ page }) => {
  await dashboard(page);
  const settings = page.getByRole("menuitem", { name: /系统设置$/ });
  const supplier = page.getByRole("menuitem", { name: /供应商质量$/ });
  await expect(settings).toBeVisible();
  await expect(supplier).toBeVisible();
  expect((await settings.boundingBox())!.y).toBeGreaterThan((await supplier.boundingBox())!.y);
  await settings.click();
  await page.getByRole("menuitem", { name: /用户管理$/ }).click();
  await expect(page).toHaveURL(/\/admin\/users$/);
  await expect(adminRow(page, "viewer")).toBeVisible();
  await adminRow(page, "viewer").getByRole("button", { name: /编辑$/ }).click();
  await expect(formSelect(page.getByRole("dialog"), "可访问工厂")).toBeVisible();
});

for (const role of ["viewer", "engineer", "manager"] as const) {
  test.describe(`普通账号 ${role}`, () => {
    test.use({ role });
    test("AUTH-01 无账号管理权限时菜单、直达页面和账号列表受控", async ({ page }) => {
      await dashboard(page);
      const { accounts } = await getSeedState();
      const fixture = accounts.find(account => account.username === role);
      const current = await me(page);
      expect(current.username).toBe(role);
      expect(current.role_key).toBe(fixture?.role_key);
      await expect(page.getByRole("menuitem", { name: /用户管理$/ })).toHaveCount(0);
      await page.goto("/admin/users");
      await expect(page).toHaveURL(/\/dashboard$/);
      await expect(page.getByRole("heading", { name: "用户管理", exact: true })).toHaveCount(0);
      expect((await apiGet(page, "/auth/users")).status()).toBe(403);
    });
  });
}

for (const role of ["viewer", "engineer"] as const) {
  test.describe(`${role} 的业务菜单`, () => {
    test.use({ role });

    test("AUTH-03 有查看权的账号可以进入 FMEA 和 8D，创建按权限开放", async ({ page }) => {
      await dashboard(page);
      await page.locator('[data-e2e="menu-grp:planning"]').click();
      await page.locator('[data-e2e="menu-grp:customer"]').click();
      await expect(page.locator('[data-e2e="menu-fmea"]')).toBeVisible();
      await expect(page.locator('[data-e2e="menu-capa"]')).toBeVisible();
      await page.locator('[data-e2e="menu-fmea"]').click();
      await expect(page).toHaveURL(/\/fmea$/);
      const create = page.locator('[data-e2e="fmea-create"]');
      if (role === "engineer") {
        await expect(create).toBeVisible();
        expect((await me(page)).factory_scope.accessible_factory_ids).toEqual([suzhou]);
        await expect(factorySelector(page)).toBeHidden();
        const { factories } = await getSeedState();
        for (const factory of factories.filter(item => item.id !== suzhou)) {
          await expect(page.getByText(factory.name, { exact: true })).toBeHidden();
        }
      } else {
        await expect(create).toBeHidden();
      }
    });
  });
}

test.describe("集团管理员多厂范围", () => {
  test.use({ role: "groupadmin" });

  test("AUTH-09 集团管理员可在多个已授权工厂间切换", async ({ page }) => {
    await dashboard(page);
    const { factories } = await getSeedState();
    const sample = factories.filter(factory => ["DC-FACT-E2E", "SH-FACT-E2E"].includes(factory.code));
    expect(sample).toHaveLength(2);
    const selector = factorySelector(page);
    await expect(selector).toBeVisible();
    const dropdown = await options(page, selector);
    for (const factory of sample) {
      await expect(option(dropdown, factory.code)).toBeVisible();
    }
  });
});

for (const role of ["viewer", "admin"] as const) {
  test.describe(`${role} 的集成权限`, () => {
    test.use({ role });

    test("AUTH-03 集成菜单由模块权限决定，用户管理仍须管理权限", async ({ page }) => {
      await dashboard(page);
      await page.locator('[data-e2e="menu-grp:admin"]').click();
      await page.locator('[data-e2e="menu-grp:integration"]').click();
      for (const module of ["erp", "mes", "plm"]) {
        await expect(page.locator(`[data-e2e="menu-grp:${module}"]`)).toBeVisible();
      }
      const userManagement = page.locator('[data-e2e="menu-admin-users"]');
      if (role === "admin") {
        await expect(userManagement).toBeVisible();
        await page.locator('[data-e2e="menu-grp:mes"]').click();
        await expect(page.locator('[data-e2e="menu-mes-dashboard"]')).toBeVisible();
      } else {
        await expect(userManagement).toBeHidden();
      }
    });
  });
}

test("AUTH-02 创建账号时可在同一表单指定角色、状态与厂线", async ({ page }) => {
  await page.goto("/admin/users");
  await page.getByRole("button", { name: /新建用户$/ }).click();
  const dialog = page.getByRole("dialog", { name: "新建用户" });
  await expect(dialog.getByRole("textbox", { name: "用户名" })).toBeVisible();
  await expect(formSelect(dialog, "角色")).toBeVisible();
  await expect.soft(dialog.getByRole("switch", { name: /状态|启用/ }), "建档时可选择是否启用").toBeVisible({ timeout });
  await expect.soft(formSelect(dialog, "可访问工厂"), "建档时可选择工厂").toBeVisible({ timeout });
  await expect.soft(lineGrantControl(dialog), "建档时可选择产品线").toBeVisible({ timeout });
});

test("AUTH-06 只显示有效工厂，产线按当前已选工厂展开", async ({ page }) => {
  const dialog = await openEdit(page, "viewer");
  const factoryControl = formSelect(dialog, "可访问工厂");
  const factoryMenu = await options(page, factoryControl);
  await expect(option(factoryMenu, ningboCode)).toBeVisible();
  await expect(option(factoryMenu, "AUTH-E2E-BLOCKED")).toHaveCount(0);
  await closePicker(dialog);
  const linePicker = lineGrantControl(dialog);
  await expect(linePicker, "分配表单应包含按工厂过滤的可访问产品线").toBeVisible({ timeout });
  const suzhouLines = await options(page, linePicker);
  await expect(option(suzhouLines, line.pv)).toBeVisible();
  await expect(option(suzhouLines, line.ctrl)).toBeVisible();
  await expect(option(suzhouLines, line.seal)).toHaveCount(0);
  await expect(option(suzhouLines, "AUTH-E2E-RETIRED")).toHaveCount(0);
  await closePicker(dialog);
  await chooseOption(page, factoryControl, ningboCode);
  await closePicker(dialog);
  const bothLines = await options(page, linePicker);
  await expect(option(bothLines, line.seal)).toBeVisible();
  await expect(option(bothLines, "AUTH-E2E-BLOCKED-LN")).toHaveCount(0);
});

test("AUTH-06 保存前可看到新增和保留的有效范围", async ({ page }) => {
  const dialog = await openEdit(page, "viewer");
  const menu = await options(page, formSelect(dialog, "可访问工厂"));
  await expect(menu).toBeInViewport({ ratio: 1 });
  await option(menu, ningboCode).click({ timeout });
  await closePicker(dialog);
  const summary = dialog.getByRole("region", { name: /授权变更|范围预览|生效范围/ });
  await expect(summary, "编辑表单应展示当前修改对有效范围的影响").toBeVisible({ timeout });
  await expect(summary.getByText(/新增.*宁波/)).toBeVisible();
  await expect(summary.getByText(/保留.*控制组件/)).toBeVisible();
});

test("AUTH-08 删除工厂后重选不会自动恢复其产品线", async ({ page }) => {
  const username = "auth_e2e_revoke";
  await page.goto("/admin/users");
  const users = await read<Account[]>(await apiGet(page, "/auth/users"));
  const before = users.find(account => account.username === username)!;
  expect(grants(before)).toEqual([line.ctrl, line.seal]);
  const dialog = await openEdit(page, username);
  try {
    await removeFactory(dialog, ningboCode);
    const removed = await saveEdit(page, dialog);
    expect(removed.factory_scope.accessible_factory_ids).toEqual([suzhou]);
    expect.soft(grants(removed), "保存后旧工厂下的线同时撤销").toEqual([line.ctrl]);

    await openEditDialog(page, username);
    await chooseOption(page, formSelect(dialog, "可访问工厂"), ningboCode);
    await closePicker(dialog);
    const readded = await saveEdit(page, dialog);
    expect(readded.factory_scope.accessible_factory_ids?.sort()).toEqual([suzhou, ningbo].sort());
    expect(grants(readded), "重新勾选厂后须重新明确授权产品线").toEqual([line.ctrl]);
  } finally {
    const response = await page.request.patch(`/api/auth/users/${before.user_id}`, {
      headers: await authHeaders(page),
      data: { factory_ids: [suzhou, ningbo], product_line_codes: [line.ctrl, line.seal], default_factory_id: suzhou },
    });
    expect(response.ok(), "恢复撤销工厂测试的授权基线").toBe(true);
  }
});

for (const { username, factoryIds } of [
  { username: "auth_e2e_empty", factoryIds: [] },
  { username: "auth_e2e_factory", factoryIds: [suzhou] },
]) {
  test(`AUTH-09 ${username} 显示未分配产品线并返回空业务记录`, async ({ browser, watchContrast }) => {
    const context = await browser.newContext({ baseURL: "http://localhost:5174" });
    try {
      const page = await watchContrast(await context.newPage());
      await page.addInitScript(() => localStorage.setItem("openqms_locale", "zh-CN"));
      await page.goto("/login");
      await login(page, username, "viewer");
      const account = await me(page);
      expect(account.factory_scope.accessible_factory_ids).toEqual(factoryIds);
      expect(grants(account)).toEqual([]);
      const records = await read<{ items: unknown[]; total: number }>(await apiGet(page, "/iqc/inspections"));
      expect(records).toMatchObject({ items: [], total: 0 });
      await expect(page.locator("header").getByText("未分配产品线", { exact: true }), "空授权应明确提示").toBeVisible({ timeout });
    } finally {
      await context.close();
    }
  });
}

test.describe("授权后的质量页面", () => {
  test.use({ role: "viewer" });

  test("AUTH-01 AUTH-03 本人能从账号菜单核对角色和实际厂线", async ({ page }) => {
    await dashboard(page);
    const account = await me(page);
    expect(account.role_key).toBe("viewer");
    expect(account.permissions.iqc).toBe(1);
    await page.locator("header").getByText(account.display_name ?? account.username, { exact: true }).hover();
    await expect(page.getByText("退出登录", { exact: true })).toBeVisible();
    const profile = page.getByRole("menuitem", { name: /我的权限|我的授权|账号信息/ });
    await expect(profile, "账号菜单应提供本人角色、动作和有效范围入口").toBeVisible({ timeout });
    await profile.click();
    const info = page.getByRole("dialog");
    await expect(info.getByText(/viewer|查看者/)).toBeVisible();
    await expect(info.getByText(/苏州/).first()).toBeVisible();
    await expect(info.getByText(/控制组件/).first()).toBeVisible();
    await expect(info.getByText(/宁波|泵阀/)).toHaveCount(0);
  });

  test("AUTH-09 AUTH-11 单线 Viewer 的选择器、详情及业务按钮符合权限", async ({ page }) => {
    await dashboard(page);
    expect(grants(await me(page))).toEqual([line.ctrl]);
    await expect(factorySelector(page)).toHaveCount(0);
    const productOptions = await options(page, lineSelector(page));
    await expect(option(productOptions, line.ctrl)).toBeVisible();
    await expect.soft(option(productOptions, line.pv), "产品线选择器不得包含同厂未授权线").toHaveCount(0, { timeout });
    await expect(option(productOptions, line.seal)).toHaveCount(0);
    const allowed = await inspectDetail(page, inspection.ctrl.id, suzhou);
    expect((await read<{ inspection_no: string }>(allowed)).inspection_no).toBe(inspection.ctrl.no);
    await expect.soft(closedAccess, "同厂外线详情应被拒绝").toContain((await inspectDetail(page, inspection.pv.id, suzhou)).status());
    await page.goto("/iqc/inspections");
    await expect(page.getByRole("heading", { name: "来料检验", exact: true, level: 1 })).toBeVisible();
    await expect(page.getByText(inspection.ctrl.no, { exact: true })).toBeVisible();
    await expect(page.getByText(inspection.pv.no, { exact: true })).toHaveCount(0);
    await expect(page.getByRole("button", { name: /新建检验单$/ })).toHaveCount(0);
  });
});

test.describe("Manager 多厂线范围", () => {
  test.use({ role: "manager" });

  test("AUTH-09 Manager 切到宁波时选择器只显示该厂已授权产品线", async ({ page }) => {
    await dashboard(page);
    const account = await me(page);
    expect(account.factory_scope.accessible_factory_ids?.sort()).toEqual([suzhou, ningbo].sort());
    expect(grants(account)).toEqual([line.pv, line.seal]);
    await chooseOption(page, factorySelector(page), ningboCode);
    await expect.poll(() => page.evaluate(() => localStorage.getItem("current_factory_id"))).toBe(ningbo);
    const selector = lineSelector(page);
    await selector.click();
    const combobox = selector.getByRole("combobox");
    await expect(combobox).toHaveAttribute("aria-expanded", "true");
    const listId = await combobox.getAttribute("aria-controls");
    expect(Boolean(listId), "产品线选择器已展开对应清单").toBe(true);
    const lineMenu = page.locator(".ant-select-dropdown").filter({ has: page.locator(`[id="${listId}"]`) });
    await expect(option(lineMenu, line.seal)).toBeVisible();
    await expect(lineMenu.locator(".ant-select-item-option-content"),
      "宁波选择器应只列出密封件产品线").toHaveText([new RegExp(line.seal)], { timeout });
  });
});

// This test intentionally revokes a real session. Never log out the stored
// admin session shared by the other independent browser contexts.
base("AUTH-14 同一浏览器实际退出 Admin、登录 Viewer 后清理旧厂线、任务与集团入口", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("openqms_locale", "zh-CN"));
  await page.goto("/login");
  await login(page, "admin");
  const previousSession = await authHeaders(page);
  const admin = await me(page);
  expect(admin.role_key).toBe("admin");
  expect((await apiGet(page, "/group/dashboard")).ok()).toBe(true);
  const groupMenu = page.getByRole("menuitem", { name: /集团管理$/ });
  await expect(groupMenu).toBeVisible();
  await chooseOption(page, lineSelector(page), line.pv);
  await expect.poll(() => page.evaluate(() => localStorage.getItem("openqms_product_line"))).toBe(line.pv);
  const staleKpi = page.getByRole("button", { name: /超期任务.*当前值 1/ });
  await expect(staleKpi).toBeVisible();
  await page.goto(`/iqc/inspections/${inspection.pv.id}`);
  await expect(page.getByText(inspection.pv.no, { exact: true })).toBeVisible();

  await page.getByRole("menuitem", { name: /(^| )仪表盘$/ }).click();
  await expect(staleKpi).toBeVisible();
  let releaseOld = () => {};
  const hold = new Promise<void>(resolve => { releaseOld = resolve; });
  let oldData: APIResponse | undefined;
  let oldDelivered = false;
  await page.route("**/api/dashboard/widgets?*", async route => {
    oldData = await route.fetch();
    await hold;
    await route.fulfill({ response: oldData });
    oldDelivered = true;
  }, { times: 1 });
  try {
    await page.getByRole("button", { name: /刷新$/ }).click();
    await expect.poll(() => oldData?.status(), { message: "已收到实际的 Admin 工作台响应" }).toBe(200);
    await page.locator("header").getByText(admin.display_name ?? admin.username, { exact: true }).hover();
    await page.getByText("退出登录", { exact: true }).click();
    await login(page, "viewer");
    await expect.poll(async () => {
      const response = await page.request.get("/api/auth/me", { headers: previousSession });
      return response.status();
    }, { message: "已退出的管理员会话不能再次访问个人资料" }).toBe(401);
  } finally {
    releaseOld();
  }
  await expect.poll(() => oldDelivered).toBe(true);
  await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  expect((await me(page)).username).toBe("viewer");
  expect((await apiGet(page, "/group/dashboard")).status()).toBe(403);
  await expect(groupMenu).toHaveCount(0);
  await expect.soft(staleKpi, "Viewer 的工作台不保留泵阀线超期指标").toHaveCount(0, { timeout });
  await expect.configure({ soft: true }).poll(() => page.evaluate(() => localStorage.getItem("openqms_product_line")), {
    message: "退出后原泵阀线筛选应清除",
    timeout,
  }).not.toBe(line.pv);
  await page.reload();
  await expect(page.getByRole("heading", { name: title })).toBeVisible();
  await expect(groupMenu).toHaveCount(0);
  await page.goBack();
  await expect.soft(page.getByText(inspection.pv.no, { exact: true }), "浏览器后退不会重新打开旧授权记录").toHaveCount(0, { timeout });
});

test("AUTH-20 授予与撤销宁波后，管理员设置和同一 Viewer 会话可以回查业务结果", async ({ page, browser, watchContrast }) => {
  await page.goto("/admin/users");
  const context = await browser.newContext({ baseURL: "http://localhost:5174" });
  try {
    const viewer = await watchContrast(await context.newPage());
    await viewer.addInitScript(() => localStorage.setItem("openqms_locale", "zh-CN"));
    await viewer.goto("/login");
    await login(viewer, "auth_e2e_grant", "viewer");
    const before = await me(viewer);
    expect(before.factory_scope.accessible_factory_ids).toEqual([suzhou]);
    expect(grants(before)).toEqual([line.ctrl]);
    expect(closedAccess).toContain((await inspectDetail(viewer, inspection.seal.id, ningbo)).status());
    const beforeSuzhou = await inspectList(viewer, suzhou);
    expect(beforeSuzhou.items.map(row => row.inspection_no)).toEqual([inspection.ctrl.no]);

    const dialog = await openEdit(page, before.username);
    await chooseOption(page, formSelect(dialog, "可访问工厂"), ningboCode);
    await closePicker(dialog);
    const grantControl = lineGrantControl(dialog);
    await expect.soft(grantControl, "新增工厂时须能授予其密封件产品线").toBeVisible({ timeout });
    if (await grantControl.isVisible()) {
      await chooseOption(page, grantControl, line.seal);
      await closePicker(dialog);
    }
    const afterAdd = await saveEdit(page, dialog);
    expect(afterAdd.factory_scope.accessible_factory_ids?.sort()).toEqual([suzhou, ningbo].sort());
    expect.soft(grants(afterAdd), "管理端读取已保存的一厂一线新增授权").toEqual([line.ctrl, line.seal]);

    await viewer.reload();
    await expect(viewer.getByRole("heading", { name: title })).toBeVisible();
    await expect(factorySelector(viewer)).toBeVisible();
    await chooseOption(viewer, factorySelector(viewer), ningboCode);
    await viewer.getByRole("menuitem", { name: /供应商质量$/ }).click();
    await viewer.getByRole("menuitem", { name: /来料检验$/ }).click();
    await viewer.getByRole("menuitem", { name: /^检验单$/ }).click();
    await expect(viewer).toHaveURL(/\/iqc\/inspections$/);
    await expect(viewer.getByRole("heading", { name: "来料检验", exact: true, level: 1 })).toBeVisible();
    await expect.soft(viewer.getByText(inspection.seal.no, { exact: true }), "授权后的宁波来料单能在业务页面查到").toBeVisible({ timeout });
    const ningboList = await inspectList(viewer, ningbo);
    expect.soft(ningboList.items.map(row => row.inspection_no)).toEqual([inspection.seal.no]);
    const detail = await inspectDetail(viewer, inspection.seal.id, ningbo);
    expect.soft(detail.ok(), "已授权的宁波检验单详情可以打开").toBe(true);
    if (detail.ok()) {
      expect((await detail.json() as { inspection_no: string }).inspection_no).toBe(inspection.seal.no);
    }
    expect((await apiGet(viewer, "/group/dashboard")).status()).toBe(403);

    await openEditDialog(page, before.username);
    await removeFactory(dialog, ningboCode);
    const afterRemove = await saveEdit(page, dialog);
    expect(afterRemove.factory_scope.accessible_factory_ids).toEqual([suzhou]);
    expect(grants(afterRemove)).toEqual([line.ctrl]);

    const updatedScope = await me(viewer);
    expect(updatedScope.factory_scope.accessible_factory_ids).toEqual([suzhou]);
    expect(closedAccess).toContain((await inspectDetail(viewer, inspection.seal.id, ningbo)).status());
    expect(await inspectList(viewer, suzhou)).toEqual(beforeSuzhou);
    await viewer.reload();
    await expect(viewer.getByRole("heading", { name: "来料检验", exact: true, level: 1 })).toBeVisible();
    await expect(factorySelector(viewer)).toHaveCount(0);
    await expect(viewer.getByText(inspection.seal.no, { exact: true })).toHaveCount(0);
    await expect(viewer.getByText(inspection.ctrl.no, { exact: true })).toBeVisible();
    const logs = await read<{ items: { record_id: string; action: string }[] }>(
      await apiGet(page, "/admin/logs/audit", { table_name: "users", action: "UPDATE" }),
    );
    expect(logs.items.filter(row => row.record_id === before.user_id && row.action === "UPDATE").length).toBeGreaterThanOrEqual(2);
  } finally {
    const result = await read<Account[]>(await apiGet(page, "/auth/users"));
    const actor = result.find(account => account.username === "auth_e2e_grant");
    if (actor?.factory_scope.accessible_factory_ids?.includes(ningbo)) {
      const response = await page.request.patch(`/api/auth/users/${actor.user_id}`, {
        headers: await authHeaders(page),
        data: { factory_ids: [suzhou], product_line_codes: [line.ctrl], default_factory_id: suzhou },
      });
      expect(response.ok(), "恢复试验账号的苏州授权").toBe(true);
    }
    await context.close();
  }
});

test("AUTH-03 审查标准加载和保存失败可重试，保留草稿并验证落库", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", error => errors.push(error.name));
  const list = "**/api/admin/review-skills*";
  await page.route(list, route => route.fulfill({ status: 500, json: {} }));
  await page.goto("/admin/review-skills");
  await expect(page.getByText("审查标准加载失败")).toBeVisible();
  await page.unroute(list);
  await page.getByRole("button", { name: /重\s*试/ }).click();
  const edit = page.getByRole("button", { name: /编\s*辑/ }).first();
  await edit.click();
  const drawer = page.getByRole("dialog");
  const field = drawer.getByRole("textbox");
  const save = drawer.getByRole("button", { name: /保\s*存/ });
  await field.fill("  ");
  await expect(save).toBeDisabled();
  const draft = "门禁测试专用审查标准";
  await field.fill(draft);
  await page.route("**/api/admin/review-skills/*", route => route.fulfill({ status: 500, json: {} }), { times: 1 });
  await save.click();
  await expect(page.getByText("保存失败，修改已保留，请重试")).toBeVisible();
  await expect(field).toHaveValue(draft);
  await save.click();
  await expect(page.getByText("审查标准已保存")).toBeVisible();
  await expect(drawer).toBeHidden();
  await page.reload();
  await edit.click();
  await expect(drawer).toBeInViewport({ ratio: 1 });
  await expect(field).toHaveValue(draft);
  expect(errors).toEqual([]);
});

test("AUTH-03 跨系统追溯按生产当时的图纸展示，重新查询失败撤下旧证据", async ({ page }) => {
  await page.goto("/erp/traceability");
  await page.getByText("跨系统追溯", { exact: true }).click();
  const input = page.getByPlaceholder("输入批次号");
  await input.fill("L1120");
  await input.press("Enter");
  for (const value of ["GR-2026-1120", "WO-2026-0420", "P1123", "LT-07", "气密异常", "Rev.A", "Rev.B"]) {
    await expect(page.getByText(value, { exact: true }).first()).toBeVisible();
  }
  await expect(page.getByRole("row", { name: /PLM 开工时有效图纸/ })).toContainText("Rev.A");
  await expect(page.getByRole("row", { name: /PLM 后续变更/ })).toContainText("Rev.B");
  await page.getByText("查看来源、版本与同步时间").click();
  await expect(page.locator("details").filter({ hasText: /[a-f0-9]{64}/ })).toBeVisible();
  await page.route("**/api/erp/production-trace*", route => route.fulfill({ status: 403, json: {} }));
  await input.press("Enter");
  await expect(page.getByText("追溯查询失败")).toBeVisible();
  await expect(page.getByText("P1123", { exact: true })).toHaveCount(0);
});

test("AUTH-03 ERP 追溯拦截空查询和重复回车，失败后可重试", async ({ page }) => {
  let requests = 0;
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/api/erp/traceability*", async route => {
    requests++;
    if (requests === 1) {
      await pending;
      return route.fulfill({ status: 500, json: {} });
    }
    await route.fulfill({ json: { nodes: [{ id: "lot", type: "erp_lot", label: "测试批次-01" }], edges: [], gaps: [] } });
  });
  await page.goto("/erp/traceability");
  const input = page.getByRole("main").getByRole("textbox").first();
  const search = page.getByRole("button", { name: /查\s*询/ });
  await input.fill("   ");
  await expect(search).toBeDisabled();
  await input.fill("A1");
  try {
    await input.press("Enter");
    await page.keyboard.press("Enter");
    await expect(input).toBeDisabled();
    await expect.poll(() => requests).toBe(1);
  } finally {
    release();
  }
  await expect(page.getByText("追溯查询失败")).toBeVisible();
  await search.click();
  await expect(page.getByText("测试批次-01")).toBeVisible();
  expect(requests).toBe(2);
  await input.fill("A2");
  await expect(page.getByText("测试批次-01")).toBeHidden();
});
