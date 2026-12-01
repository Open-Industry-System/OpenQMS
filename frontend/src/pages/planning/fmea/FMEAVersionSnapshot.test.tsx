import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { App } from "antd";
import FMEAEditorPage from "./FMEAEditorPage";
import type { FMEADocument, GraphEdge, GraphNode } from "../../../types";

const mocks = vi.hoisted(() => ({
  getFMEA: vi.fn(),
  getFMEAVersion: vi.fn(),
  listFMEAVersions: vi.fn(),
  canEdit: vi.fn(),
  startEditing: vi.fn(),
}));

vi.mock("antd", async () => {
  const actual = await vi.importActual<typeof import("antd")>("antd");
  return {
    ...actual,
    App: Object.assign(
      ({ children }: { children: React.ReactNode }) => <>{children}</>,
      { useApp: () => ({ message: { warning: vi.fn(), success: vi.fn(), error: vi.fn(), info: vi.fn() }, modal: {}, notification: {} }) }
    ),
  };
});

vi.mock("../../../api/fmea", () => ({
  getFMEA: mocks.getFMEA,
  updateFMEA: vi.fn(),
  transitionFMEA: vi.fn(),
}));
vi.mock("../../../api/version", () => ({
  getFMEAVersion: mocks.getFMEAVersion,
  listFMEAVersions: mocks.listFMEAVersions,
}));
vi.mock("../../../api/specialCharacteristic", () => ({
  syncFromFMEA: vi.fn(),
  getSeverityWarnings: vi.fn().mockResolvedValue({ warnings: [] }),
}));
vi.mock("../../../api/lessonsLearned", () => ({ getFMEALessons: vi.fn() }));
vi.mock("../../../api/graph", () => ({
  getImpactChain: vi.fn(),
  getCauseChain: vi.fn(),
  normalizeGraphData: vi.fn((nodes: unknown, edges: unknown) => ({ nodes, edges })),
}));
vi.mock("../../../api/changeImpact", () => ({ analyzeChangeImpact: vi.fn() }));
vi.mock("../../../store/authStore", () => ({
  useAuthStore: (selector: (s: { user: unknown }) => unknown) => selector({ user: { user_id: "u1", role_key: "admin" } }),
}));
vi.mock("../../../hooks/usePermission", () => ({
  usePermission: () => ({ canEdit: mocks.canEdit, canApprove: () => true }),
}));
vi.mock("../../../hooks/useCollaboration", () => ({
  useCollaboration: () => ({
    activeUsers: [],
    startEditing: mocks.startEditing,
    stopEditing: vi.fn(),
    isSyncing: false,
  }),
}));
vi.mock("../../../components/dfmea/SmartSuggestionDropdown", () => ({
  default: ({ value, disabled }: { value: string; disabled?: boolean }) => <input aria-label="smart-suggestion" value={value} disabled={disabled} readOnly />,
}));
vi.mock("../../../components/dfmea/StructureTree", () => ({ default: () => <div data-testid="dfmea-structure-tree" /> }));
vi.mock("../../../components/dfmea/ParameterDiagram", () => ({ default: () => <div data-testid="parameter-diagram" /> }));
vi.mock("../../../components/lessons/LessonsLearnedModal", () => ({ default: () => null }));
// VersionHistoryTab is not mocked - the real component triggers onViewSnapshot
vi.mock("../../../components/version/CreateVersionModal", () => ({ default: () => null }));
vi.mock("../../../components/version/RollbackConfirmModal", () => ({ default: () => null }));
vi.mock("../../../components/version/VersionCompareView", () => ({ default: () => <div data-testid="version-compare" /> }));
vi.mock("../../../components/cross-links/RelatedCAPAList", () => ({ default: () => <div data-testid="related-capa" /> }));
vi.mock("../../../components/graph", () => ({
  GraphCanvas: () => <div data-testid="graph-canvas" />,
  GraphToolbar: () => <div data-testid="graph-toolbar" />,
  NodeDetailDrawer: () => null,
  GraphLegend: () => <div data-testid="graph-legend" />,
}));
vi.mock("../../../components/change-impact", () => ({ ImpactReportPanel: () => <div data-testid="impact-report" /> }));
vi.mock("../../../components/collaboration", () => ({
  CollaborationBar: () => <div data-testid="collaboration-bar" />,
  ActiveUserIndicator: () => <div data-testid="active-user" />,
  ConflictResolutionModal: () => null,
}));
vi.mock("../../../components/design", () => ({
  PageShell: ({ children, title, extra }: { children: React.ReactNode; title?: React.ReactNode; extra?: React.ReactNode }) => (
    <div>
      <h1>{title}</h1>
      <div>{extra}</div>
      {children}
    </div>
  ),
  DataCard: ({ children, title, extra }: { children: React.ReactNode; title?: React.ReactNode; extra?: React.ReactNode }) => (
    <section>
      <h2>{title}</h2>
      <div>{extra}</div>
      {children}
    </section>
  ),
  StatusBadge: ({ children }: { children: React.ReactNode }) => <span>{children}</span>,
}));
vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const node = (id: string, type: string, name = id): GraphNode => ({ id, type, name, severity: 0, occurrence: 0, detection: 0 });

function makeDoc(nodes: GraphNode[], edges: GraphEdge[]): FMEADocument {
  return {
    fmea_id: "fmea-1", document_no: "PFMEA-1", title: "doc", fmea_type: "PFMEA",
    product_line_code: "DC-DC-100", status: "draft", version: 1,
    graph_data: { nodes, edges, wizardScope: { wizard_completed: true } },
    lock_version: 1, created_by: "u1", created_at: "2026-06-18T00:00:00Z",
    updated_at: "2026-06-18T00:00:00Z", approved_by: null, approved_at: null,
  };
}

function renderEditor() {
  return render(
    <App>
      <MemoryRouter initialEntries={["/fmea/fmea-1"]}>
        <Routes><Route path="/fmea/:id" element={<FMEAEditorPage />} /></Routes>
      </MemoryRouter>
    </App>
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.canEdit.mockReturnValue(true);
  mocks.getFMEA.mockResolvedValue(makeDoc([node("f1", "ProcessItemFunction", "Current function")], []));
  mocks.listFMEAVersions.mockResolvedValue({
    items: [{ version_id: "v1", fmea_id: "fmea-1", major_no: 1, minor_no: 0, change_type: "approve", change_summary: "v1", created_by: "u1", created_at: "2026-06-18T00:00:00Z" }],
    total: 1, page: 1, page_size: 100,
  });
  mocks.getFMEAVersion.mockResolvedValue({
    version_id: "v1", fmea_id: "fmea-1", major_no: 1, minor_no: 0, change_type: "approve",
    change_summary: "v1", created_by: "u1", created_at: "2026-06-18T00:00:00Z",
    snapshot: {
      nodes: [
        node("step", "ProcessStep", "Placement operation"),
        {
          ...node("f1", "ProcessStepFunction", "Snapshot function"),
          characteristics: [{
            id: "snapshot-product-char", kind: "product", name: "Snapshot product characteristic",
            specification: "≤0.05", unit: "mm", classification: "CC", reference: null,
            related_product_characteristic_ids: [],
          }],
        },
        node("fm1", "FailureMode", "Failure mode"),
      ],
      edges: [{ source: "step", target: "f1", type: "HAS_FUNCTION" }, { source: "f1", target: "fm1", type: "HAS_FAILURE_MODE" }],
    },
    sha256_hash: "abc",
  });
});

describe("FMEAEditorPage version snapshot", () => {
  it("loads version snapshot into read-only mode with banner", async () => {
    renderEditor();
    await waitFor(() => expect(mocks.getFMEA).toHaveBeenCalled());

    fireEvent.click(screen.getByText("tabs.versionHistory"));
    await waitFor(() => expect(mocks.listFMEAVersions).toHaveBeenCalled());
    const viewBtn = await screen.findByRole("button", { name: /history\.view/ });
    fireEvent.click(viewBtn);

    await waitFor(() => expect(mocks.getFMEAVersion).toHaveBeenCalledWith("fmea-1", 1, 0));
    await waitFor(() => expect(screen.getByText(/messages.viewingVersion/)).toBeInTheDocument());
    // go back to the editor tab to view the function column rendered from snapshot data
    fireEvent.click(screen.getByText("tabs.editor"));
    // the snapshot function name in the function column of the failure analysis table <div> is rendered (not an input), so use getByText
    await waitFor(() => expect(screen.getByText("Snapshot function")).toBeInTheDocument());
    expect(screen.getByDisplayValue("Snapshot product characteristic")).toBeDisabled();
    // read-only mode produced no collaboration event (note: no control was focused, so this asserts no side effects rather than a triggered guard)
    expect(mocks.startEditing).not.toHaveBeenCalled();
  });

  it("returns to current version on exit", async () => {
    renderEditor();
    await waitFor(() => expect(mocks.getFMEA).toHaveBeenCalled());
    fireEvent.click(screen.getByText("tabs.versionHistory"));
    const viewBtn = await screen.findByRole("button", { name: /history\.view/ });
    fireEvent.click(viewBtn);
    await waitFor(() => expect(screen.getByText(/messages.viewingVersion/)).toBeInTheDocument());

    fireEvent.click(screen.getByText("actions.exitVersion"));
    await waitFor(() => expect(mocks.getFMEA.mock.calls.length).toBeGreaterThanOrEqual(2));
    await waitFor(() => expect(screen.queryByText(/messages.viewingVersion/)).not.toBeInTheDocument());
  });

  it("stays in snapshot mode if reload fails on exit (no unhandled rejection)", async () => {
    renderEditor();
    await waitFor(() => expect(mocks.getFMEA).toHaveBeenCalled());
    fireEvent.click(screen.getByText("tabs.versionHistory"));
    const viewBtn = await screen.findByRole("button", { name: /history\.view/ });
    fireEvent.click(viewBtn);
    await waitFor(() => expect(screen.getByText(/messages.viewingVersion/)).toBeInTheDocument());

    // Make the exit reload fail.
    mocks.getFMEA.mockRejectedValueOnce({ response: { data: { detail: "network down" } } });
    fireEvent.click(screen.getByText("actions.exitVersion"));
    // Banner stays (still in snapshot mode), no unhandled rejection thrown.
    await waitFor(() => expect(mocks.getFMEA.mock.calls.length).toBeGreaterThanOrEqual(2));
    expect(await screen.findByText(/messages.viewingVersion/)).toBeInTheDocument();
  });
});
