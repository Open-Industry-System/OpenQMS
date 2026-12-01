import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { App } from "antd";
import FMEAListPage from "./FMEAListPage";
import i18n from "../../../i18n";

// vi.mock factory is hoisted, so vi.hoisted must expose mock functions to the test body
const mocks = vi.hoisted(() => ({
  listFMEAs: vi.fn(),
  createFMEA: vi.fn(),
  deleteFMEA: vi.fn(),
}));

vi.mock("../../../api/fmea", () => ({
  listFMEAs: mocks.listFMEAs,
  createFMEA: mocks.createFMEA,
  deleteFMEA: mocks.deleteFMEA,
}));

// store called as a selector, so the mock must execute it selector
vi.mock("../../../store/authStore", () => ({
  useAuthStore: (selector: (s: { user: unknown }) => unknown) =>
    selector({ user: { user_id: "u1", role: "admin" } }),
}));

vi.mock("../../../hooks/usePermission", () => ({
  usePermission: () => ({ canEdit: () => true }),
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

function renderAt(path: string) {
  return render(
    <App>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/fmea" element={<FMEAListPage />} />
        </Routes>
      </MemoryRouter>
    </App>
  );
}

beforeEach(() => {
  vi.clearAllMocks();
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

    const searchInput = screen.getByPlaceholderText(/search|Suchen/i);
    fireEvent.change(searchInput, { target: { value: "Welding" } });
    fireEvent.keyDown(searchInput, { key: "Enter", code: "Enter" });

    await vi.waitFor(() => {
      const call = mocks.listFMEAs.mock.calls[mocks.listFMEAs.mock.calls.length - 1][0];
      expect(call.search).toBe("Welding");
    });
  });

  it("reset clears all filters incl. legacy params and requests unfiltered list", async () => {
    // initial URL contains both new parameters and legacy compatibility parameters risk / pending_approval
    renderAt("/fmea?status=draft&type=PFMEA&high_rpn=true&search=foo&risk=high&pending_approval=true");
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalled());

    const resetBtn = screen.getByRole("button", { name: /reset|Zurücksetzen/i });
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

    fireEvent.click(screen.getByRole("button", { name: /reset|Zurücksetzen/i }));
    await vi.waitFor(() => {
      const call = mocks.listFMEAs.mock.calls[mocks.listFMEAs.mock.calls.length - 1][0];
      expect(call.pending).toBeUndefined();
    });
  });
});

describe("FMEAListPage create error", () => {
  // reuse list mock defaults to avoid module-level state pollution from beforeEach
  beforeEach(async () => {
    mocks.listFMEAs.mockResolvedValue({ items: [], total: 0, page: 1, page_size: 20 });
    // lock the language and assert the localised text (instead of passing through the English detail)
    await i18n.changeLanguage("de-DE");
  });

  it("maps duplicate document_no error to a localized German message", async () => {
    // the backend returns 400 + English detail for a duplicate document number, see fmea_service.create_fmea
    const detail = "FMEA document number 'PFMEA-2026-001' already exists.";
    mocks.createFMEA.mockRejectedValueOnce({
      response: { status: 400, data: { detail } },
    });

    renderAt("/fmea");
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalled());

    // open the create dialog
    fireEvent.click(await screen.findByRole("button", { name: /new fmea|Neu/i }));

    // the placeholder contains in both languages "PFMEA-2026-001" / "SMT", so it can be located reliably
    const docNoInput = await screen.findByPlaceholderText(/PFMEA-2026-001/i);
    fireEvent.change(docNoInput, { target: { value: "PFMEA-2026-001" } });
    const titleInput = await screen.findByPlaceholderText(/SMT/i);
    fireEvent.change(titleInput, { target: { value: "Test title" } });

    // submit (antd Modal default OK button)
    fireEvent.click(screen.getByRole("button", { name: /^ok$/i }));

    await vi.waitFor(() => expect(mocks.createFMEA).toHaveBeenCalled());
    // after frontend mapping: English detail -> localised text: document number PFMEA-2026-001 already exists...
    await vi.waitFor(() => {
      expect(screen.getByText(/Dokumentnummer „PFMEA-2026-001“ existiert bereits/)).toBeInTheDocument();
    });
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

    fireEvent.click(await screen.findByRole("button", { name: /new fmea|Neu/i }));

    // select DFMEA: the option text of the type Select in the modal is the full name, match the start "DFMEA -"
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
    fireEvent.change(titleInput, { target: { value: "DFMEA Title" } });

    fireEvent.click(screen.getByRole("button", { name: /^ok$/i }));

    await vi.waitFor(() => expect(mocks.createFMEA).toHaveBeenCalled());
    await vi.waitFor(() => expect(navigate).toHaveBeenCalledWith("/fmea/wizard/dfmea-1"));
  });

  it("navigates to PFMEA wizard on create fmea_type=PFMEA", async () => {
    mocks.createFMEA.mockResolvedValue({ fmea_id: "pfmea-1", fmea_type: "PFMEA" });

    renderAt("/fmea");
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalled());

    fireEvent.click(await screen.findByRole("button", { name: /new fmea|Neu/i }));

    const docNoInput = await screen.findByPlaceholderText(/PFMEA-2026-001/i);
    fireEvent.change(docNoInput, { target: { value: "PFMEA-2026-002" } });
    const titleInput = await screen.findByPlaceholderText(/SMT/i);
    fireEvent.change(titleInput, { target: { value: "PFMEA Title" } });

    fireEvent.click(screen.getByRole("button", { name: /^ok$/i }));

    await vi.waitFor(() => expect(mocks.createFMEA).toHaveBeenCalled());
    await vi.waitFor(() => expect(navigate).toHaveBeenCalledWith("/fmea/pfmea-wizard/pfmea-1"));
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

    const editBtn = await screen.findByRole("button", { name: /edit|Bearbeiten/i });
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

    const editBtn = await screen.findByRole("button", { name: /edit|Bearbeiten/i });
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
    // draft + rework each have one delete button; approved / in_review have none
    const delButtons = await screen.findAllByRole("button", { name: /delete|Löschen/i });
    expect(delButtons).toHaveLength(2);
  });

  it("confirms deletion, calls deleteFMEA, and refreshes the list", async () => {
    mocks.listFMEAs.mockResolvedValue({ items: [draftItem], total: 1, page: 1, page_size: 20 });

    renderAt("/fmea");
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalledTimes(1));

    const delBtn = await screen.findByRole("button", { name: /delete|Löschen/i });
    fireEvent.click(delBtn);

    // Popconfirm confirm button (locate by container class to avoid clashing with the trigger button Delete)
    let okBtn: HTMLElement | null = null;
    await vi.waitFor(() => {
      okBtn = document.querySelector(".ant-popconfirm-buttons .ant-btn-primary");
      expect(okBtn).toBeTruthy();
    });
    fireEvent.click(okBtn!);

    await vi.waitFor(() => expect(mocks.deleteFMEA).toHaveBeenCalledWith("fmea-draft-1"));
    // the list must be fetched again after delete
    await vi.waitFor(() => expect(mocks.listFMEAs).toHaveBeenCalledTimes(2));
  });
});
