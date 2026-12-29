import * as analytics from "../../../utils/a7s";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { MemoryRouter, Route, Routes, parsePath } from "react-router-dom";
import { App, ConfigProvider } from "antd";
import FMEAListPage from "./FMEAListPage";
import i18n from "../../../i18n";

// vi.mock factory 被 hoist，必须用 vi.hoisted 暴露 mock 函数给测试体引用
const mocks = vi.hoisted(() => ({
  listFMEAs: vi.fn(),
  createFMEA: vi.fn(),
  deleteFMEA: vi.fn(),
  username: "employee",
  canEdit: true,
}));

vi.mock("../../../api/fmea", () => ({
  listFMEAs: mocks.listFMEAs,
  createFMEA: mocks.createFMEA,
  deleteFMEA: mocks.deleteFMEA,
}));

// store 以 selector 方式调用，mock 必须执行 selector
vi.mock("../../../store/authStore", () => ({
  useAuthStore: (selector: (s: { user: unknown }) => unknown) =>
    selector({ user: { user_id: "u1", username: mocks.username } }),
}));

vi.mock("../../../hooks/usePermission", () => ({
  usePermission: () => ({ canEdit: () => mocks.canEdit }),
}));

vi.mock("../../../store/productLineStore", () => ({
  useProductLineStore: (selector: (s: { selected: string }) => unknown) =>
    selector({ selected: "DC-DC-100" }),
}));

const navigate = vi.fn();
vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual<typeof import("react-router-dom")>("react-router-dom");
  return { ...actual, useNavigate: () => navigate };
});

function renderAt(path: string, state?: { startDemoFmea: boolean }) {
  const entry = state ? { ...parsePath(path), state } : path;
  return render(
    <ConfigProvider theme={{ token: { motion: false } }}>
      <App>
        <MemoryRouter initialEntries={[entry]}>
          <Routes>
            <Route path="/fmea" element={<FMEAListPage />} />
          </Routes>
        </MemoryRouter>
      </App>
    </ConfigProvider>
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.username = "employee";
  mocks.canEdit = true;
  mocks.listFMEAs.mockResolvedValue({ items: [], total: 0, page: 1, page_size: 20 });
});

describe("FMEAListPage filters", () => {
  it("renders without crashing and requests first page", async () => {
    renderAt("/fmea");
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalled());
  });

  it("reads legacy ?risk=high and sends high_rpn=true", async () => {
    renderAt("/fmea?risk=high");
    await vi.waitFor(() => {
      const call = mocks.listFMEAs.mock.calls[mocks.listFMEAs.mock.calls.length - 1][0];
      expect(call.high_rpn).toBe(true);
    });
  });

  it("reads legacy ?pending_approval=true and sends status=in_review", async () => {
    renderAt("/fmea?pending_approval=true");
    await vi.waitFor(() => {
      const call = mocks.listFMEAs.mock.calls[mocks.listFMEAs.mock.calls.length - 1][0];
      expect(call.status).toBe("in_review");
    });
  });

  it("changing type filter sends fmea_type and resets to page 1", async () => {
    renderAt("/fmea");
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalled());

    // antd 5 Select opens on mouseDown of the .ant-select-selector (not the inner
    // combobox input). The filter bar renders two selects (status, type); the
    // modal's type select is not mounted while the modal is closed.
    // The option's visible text lives in a child .ant-select-item-option-content
    // span, so getByText can't target the clickable option element reliably —
    // query the .ant-select-item-option element directly by its textContent.
    const typeSelectSelector = document.querySelectorAll(".ant-select-selector")[1];
    fireEvent.mouseDown(typeSelectSelector);
    let option: HTMLElement | undefined;
    await vi.waitFor(() => {
      option = Array.from(
        document.querySelectorAll<HTMLElement>(".ant-select-item-option")
      ).find((el) => el.textContent === "DFMEA");
      expect(option).toBeTruthy();
    });
    fireEvent.mouseDown(option!);
    fireEvent.click(option!);

    await vi.waitFor(() => {
      const call = mocks.listFMEAs.mock.calls[mocks.listFMEAs.mock.calls.length - 1][0];
      expect(call.fmea_type).toBe("DFMEA");
      expect(call.page).toBe(1);
    });
  });

  it("search onSearch sends search param", async () => {
    renderAt("/fmea");
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalled());

    const searchInput = screen.getByPlaceholderText(/search|搜索/i);
    fireEvent.change(searchInput, { target: { value: "焊接" } });
    fireEvent.keyDown(searchInput, { key: "Enter", code: "Enter" });

    await vi.waitFor(() => {
      const call = mocks.listFMEAs.mock.calls[mocks.listFMEAs.mock.calls.length - 1][0];
      expect(call.search).toBe("焊接");
    });
  });

  it("reset clears all filters incl. legacy params and requests unfiltered list", async () => {
    // 初始 URL 同时含新参数与旧兼容参数 risk / pending_approval
    renderAt("/fmea?status=draft&type=PFMEA&high_rpn=true&search=foo&risk=high&pending_approval=true");
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalled());

    const resetBtn = screen.getByRole("button", { name: /reset|重置/i });
    fireEvent.click(resetBtn);

    await vi.waitFor(() => {
      const call = mocks.listFMEAs.mock.calls[mocks.listFMEAs.mock.calls.length - 1][0];
      expect(call.status).toBeUndefined();
      expect(call.fmea_type).toBeUndefined();
      expect(call.high_rpn).toBeUndefined();
      expect(call.search).toBeUndefined();
    });
  });
});

describe("FMEAListPage pending drilldown", () => {
  it("reads ?pending=true (dashboard drilldown) and sends pending=true", async () => {
    renderAt("/fmea?pending=true");
    await vi.waitFor(() => {
      const call = mocks.listFMEAs.mock.calls[mocks.listFMEAs.mock.calls.length - 1][0];
      expect(call.pending).toBe(true);
    });
  });

  it("reset clears the pending param", async () => {
    renderAt("/fmea?pending=true");
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalled());

    fireEvent.click(screen.getByRole("button", { name: /reset|重置/i }));
    await vi.waitFor(() => {
      const call = mocks.listFMEAs.mock.calls[mocks.listFMEAs.mock.calls.length - 1][0];
      expect(call.pending).toBeUndefined();
    });
  });
});

describe("FMEAListPage create error", () => {
  // 复用 list mock 默认值，避免 beforeEach 的 module 级状态污染
  beforeEach(async () => {
    mocks.listFMEAs.mockResolvedValue({ items: [], total: 0, page: 1, page_size: 20 });
    // 锁定中文，断言本地化文案（而非英文 detail 透传）
    await i18n.changeLanguage("zh-CN");
  });

  it("shows a validation message and keeps the create form open on a 422 array", async () => {
    const detail = [{ type: "string_type", loc: ["body", "title"], msg: "标题应为文本" }];
    mocks.createFMEA.mockRejectedValueOnce({ response: { status: 422, data: { detail } } });
    renderAt("/fmea");
    fireEvent.click(await screen.findByRole("button", { name: /new fmea|新建/i }));
    fireEvent.change(await screen.findByPlaceholderText(/PFMEA-2026-001/i), { target: { value: "PFMEA-1" } });
    fireEvent.change(screen.getByPlaceholderText(/SMT/i), { target: { value: "测试标题" } });
    fireEvent.click(screen.getByRole("button", { name: /^ok$/i }));

    expect(await screen.findByText("标题应为文本")).toBeInTheDocument();
    expect(screen.getByDisplayValue("测试标题")).toBeInTheDocument();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("maps duplicate document_no to a Chinese message without tracking creation", async ({ onTestFinished }) => {
    const tracker = vi.spyOn(analytics, "track");
    onTestFinished(() => { tracker.mockRestore(); });
    // 后端在文档编号重复时返回 400 + 英文 detail，见 fmea_service.create_fmea
    const detail = "FMEA document number 'PFMEA-2026-001' already exists.";
    mocks.createFMEA.mockRejectedValueOnce({
      response: { status: 400, data: { detail } },
    });

    renderAt("/fmea");
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalled());

    // 打开新建弹窗
    fireEvent.click(await screen.findByRole("button", { name: /new fmea|新建/i }));

    // 占位符在两种语言下都含 "PFMEA-2026-001" / "SMT"，可稳定定位
    const docNoInput = await screen.findByPlaceholderText(/PFMEA-2026-001/i);
    fireEvent.change(docNoInput, { target: { value: "PFMEA-2026-001" } });
    const titleInput = await screen.findByPlaceholderText(/SMT/i);
    fireEvent.change(titleInput, { target: { value: "测试标题" } });

    // 提交（antd Modal 默认 OK 按钮）
    fireEvent.click(screen.getByRole("button", { name: /^ok$/i }));

    await vi.waitFor(() => expect(mocks.createFMEA).toHaveBeenCalled());
    // 前端映射后：英文 detail → 中文「文档编号「PFMEA-2026-001」已存在…」
    await vi.waitFor(() => {
      expect(screen.getByText(/文档编号「PFMEA-2026-001」已存在/)).toBeInTheDocument();
    });
    expect(tracker).not.toHaveBeenCalled();
  });
});

describe("FMEAListPage create navigation", () => {
  beforeEach(() => {
    mocks.listFMEAs.mockResolvedValue({ items: [], total: 0, page: 1, page_size: 20 });
  });

  it("navigates to DFMEA wizard on create fmea_type=DFMEA", async () => {
    mocks.createFMEA.mockResolvedValue({ fmea_id: "dfmea-1", fmea_type: "DFMEA" });

    renderAt("/fmea");
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalled());

    fireEvent.click(await screen.findByRole("button", { name: /new fmea|新建/i }));

    // 选择 DFMEA：modal 中 type Select 的 option 文案是完整中文全称，匹配开头 "DFMEA -"
    const typeSelectSelector = document.querySelectorAll(".ant-select-selector")[2];
    fireEvent.mouseDown(typeSelectSelector!);
    let option: HTMLElement | undefined;
    await vi.waitFor(() => {
      option = Array.from(document.querySelectorAll<HTMLElement>(".ant-select-item-option"))
        .find((el) => el.textContent?.startsWith("DFMEA"));
      expect(option).toBeTruthy();
    });
    fireEvent.mouseDown(option!);
    fireEvent.click(option!);

    const docNoInput = await screen.findByPlaceholderText(/PFMEA-2026-001/i);
    fireEvent.change(docNoInput, { target: { value: "DFMEA-2026-002" } });
    const titleInput = await screen.findByPlaceholderText(/SMT/i);
    fireEvent.change(titleInput, { target: { value: "DFMEA 标题" } });

    fireEvent.click(screen.getByRole("button", { name: /^ok$/i }));

    await vi.waitFor(() => expect(mocks.createFMEA).toHaveBeenCalled());
    await vi.waitFor(() => expect(navigate).toHaveBeenCalledWith("/fmea/wizard/dfmea-1"));
  });

  it("tracks creation once and navigates to the PFMEA wizard", async ({ onTestFinished }) => {
    const tracker = vi.spyOn(analytics, "track");
    onTestFinished(() => { tracker.mockRestore(); });
    mocks.createFMEA.mockResolvedValue({ fmea_id: "pfmea-1", fmea_type: "PFMEA" });

    renderAt("/fmea");
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalled());

    fireEvent.click(await screen.findByRole("button", { name: /new fmea|新建/i }));

    const docNoInput = await screen.findByPlaceholderText(/PFMEA-2026-001/i);
    fireEvent.change(docNoInput, { target: { value: "PFMEA-2026-002" } });
    const titleInput = await screen.findByPlaceholderText(/SMT/i);
    fireEvent.change(titleInput, { target: { value: "PFMEA 标题" } });

    fireEvent.click(screen.getByRole("button", { name: /^ok$/i }));

    await vi.waitFor(() => expect(mocks.createFMEA).toHaveBeenCalled());
    await vi.waitFor(() => expect(navigate).toHaveBeenCalledWith("/fmea/pfmea-wizard/pfmea-1"));
    expect(tracker.mock.calls).toEqual([["fmea_created"]]);
  });
});

describe("FMEAListPage dashboard demo entry", () => {
  beforeEach(async ({ onTestFinished }) => {
    vi.stubEnv("VITE_PUBLIC_DEMO_ENABLED", "true");
    vi.stubEnv("VITE_PUBLIC_DEMO_USERNAME", "viewer");
    vi.stubEnv("VITE_PUBLIC_DEMO_PASSWORD", "placeholder");
    vi.stubEnv("VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS", JSON.stringify([
      { username: "demo-engineer", password: "placeholder" },
      { username: "demo-manager", password: "placeholder" },
    ]));
    onTestFinished(() => {
      vi.unstubAllEnvs();
    });
    await i18n.changeLanguage("zh-CN");
  });

  it("opens the existing form, then creates and tracks only after confirmation", async ({ onTestFinished }) => {
    mocks.username = "demo-engineer";
    mocks.createFMEA.mockResolvedValue({ fmea_id: "demo-1", fmea_type: "PFMEA" });
    const tracker = vi.spyOn(analytics, "track");
    onTestFinished(() => { tracker.mockRestore(); });
    renderAt("/fmea", { startDemoFmea: true });

    await vi.waitFor(() => expect(screen.getByText("合成演示样例")).toBeVisible());
    fireEvent.click(screen.getByRole("button", { name: /^ok$/i }));
    expect(await screen.findByText("请输入文档编号")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "填入示例" }));
    const title = await screen.findByDisplayValue("演示：PV-42 泵体密封圈装配 PFMEA");
    expect(title).toBeVisible();
    expect(mocks.createFMEA).not.toHaveBeenCalled();
    expect(tracker).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: /^ok$/i }));
    await vi.waitFor(() => expect(mocks.createFMEA).toHaveBeenCalledTimes(1));
    expect(mocks.createFMEA).toHaveBeenCalledWith(expect.objectContaining({
      fmea_type: "PFMEA",
      title: "演示：PV-42 泵体密封圈装配 PFMEA",
      document_no: expect.stringMatching(/^DEMO-PFMEA-[a-f0-9-]{36}$/),
    }));
    await vi.waitFor(() => expect(navigate).toHaveBeenCalledWith("/fmea/pfmea-wizard/demo-1"));
    expect(tracker.mock.calls).toEqual([["fmea_created"]]);
  });

  it("cancels a filled example without creating a record or prefilling the standard form", async () => {
    mocks.username = "demo-manager";
    renderAt("/fmea", { startDemoFmea: true });
    fireEvent.click(await screen.findByRole("button", { name: "填入示例" }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(mocks.createFMEA).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: /新建 FMEA$/ }));
    const title = await screen.findByPlaceholderText(/SMT/i);
    expect(title).toHaveValue("");
    expect(screen.queryByText("合成演示样例")).not.toBeInTheDocument();
  });

  it.each([
    { username: "viewer", canEdit: false },
    { username: "demo-engineer", canEdit: false },
    { username: "employee", canEdit: true },
  ])("does not open via demo navigation for $username with edit=$canEdit", async ({ username, canEdit }) => {
    mocks.username = username;
    mocks.canEdit = canEdit;
    renderAt("/fmea", { startDemoFmea: true });
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalled());
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(mocks.createFMEA).not.toHaveBeenCalled();
  });
});

describe("FMEAListPage draft navigation", () => {
  it("routes DFMEA incomplete drafts to the DFMEA wizard", async () => {
    mocks.listFMEAs.mockResolvedValue({
      items: [{
        fmea_id: "dfmea-draft-1",
        document_no: "DFMEA-2026-D1",
        title: "DFMEA draft",
        fmea_type: "DFMEA",
        status: "draft",
        version: 1,
        updated_at: new Date().toISOString(),
        graph_data: { wizardScope: { wizard_completed: false } },
      }],
      total: 1,
      page: 1,
      page_size: 20,
    });

    renderAt("/fmea");
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalled());

    const editBtn = await screen.findByRole("button", { name: /edit|编辑/i });
    fireEvent.click(editBtn);

    await vi.waitFor(() => expect(navigate).toHaveBeenCalledWith("/fmea/wizard/dfmea-draft-1"));
  });

  it("routes PFMEA incomplete drafts to the PFMEA wizard", async () => {
    mocks.listFMEAs.mockResolvedValue({
      items: [{
        fmea_id: "pfmea-draft-1",
        document_no: "PFMEA-2026-D1",
        title: "PFMEA draft",
        fmea_type: "PFMEA",
        status: "draft",
        version: 1,
        updated_at: new Date().toISOString(),
        graph_data: { wizardScope: { wizard_completed: false } },
      }],
      total: 1,
      page: 1,
      page_size: 20,
    });

    renderAt("/fmea");
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalled());

    const editBtn = await screen.findByRole("button", { name: /edit|编辑/i });
    fireEvent.click(editBtn);

    await vi.waitFor(() => expect(navigate).toHaveBeenCalledWith("/fmea/pfmea-wizard/pfmea-draft-1"));
  });
});

describe("FMEAListPage delete", () => {
  const draftItem = {
    fmea_id: "fmea-draft-1",
    document_no: "PFMEA-2026-DEL",
    title: "draft to delete",
    fmea_type: "PFMEA",
    status: "draft",
    version: 1,
    updated_at: new Date().toISOString(),
    graph_data: { wizardScope: { wizard_completed: true } },
  };

  beforeEach(() => {
    mocks.deleteFMEA.mockResolvedValue(undefined);
  });

  it("shows delete button only for draft / rework rows", async () => {
    mocks.listFMEAs.mockResolvedValue({
      items: [
        { ...draftItem, fmea_id: "d1", status: "draft" },
        { ...draftItem, fmea_id: "r1", status: "rework" },
        { ...draftItem, fmea_id: "a1", status: "approved" },
        { ...draftItem, fmea_id: "i1", status: "in_review" },
      ],
      total: 4,
      page: 1,
      page_size: 20,
    });

    renderAt("/fmea");
    // draft + rework 各有一个删除按钮；approved / in_review 无
    const delButtons = await screen.findAllByRole("button", { name: /delete|删除/i });
    expect(delButtons).toHaveLength(2);
  });

  it("confirms deletion, calls deleteFMEA, and refreshes the list", async () => {
    mocks.listFMEAs.mockResolvedValue({ items: [draftItem], total: 1, page: 1, page_size: 20 });

    renderAt("/fmea");
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalledTimes(1));

    const delBtn = await screen.findByRole("button", { name: /delete|删除/i });
    fireEvent.click(delBtn);

    // Popconfirm 的确认按钮（避免与触发按钮「删除」重名，按容器类名定位）
    let okBtn: HTMLElement | null = null;
    await vi.waitFor(() => {
      okBtn = document.querySelector(".ant-popconfirm-buttons .ant-btn-primary");
      expect(okBtn).toBeTruthy();
    });
    fireEvent.click(okBtn!);

    await vi.waitFor(() => expect(mocks.deleteFMEA).toHaveBeenCalledWith("fmea-draft-1"));
    // 删除后应重新拉取列表
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalledTimes(2));
  });
});
