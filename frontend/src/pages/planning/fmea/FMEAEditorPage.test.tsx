import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { App } from "antd";
import FMEAEditorPage from "./FMEAEditorPage";
import type { FMEADocument, GraphEdge, GraphNode } from "../../../types";

// ============================================================================
// Manual browser test checklist (jsdom cannot cover the real @dnd-kit pointer/collision behaviour):
//   1. Drag twice in a row: after the first swap, immediately drag another node; sorting must work.
//   2. Drag after cancel: drag out of the tree or press ESC; state resets and the next drag works.
//   3. Invalid cross-parent drag: dropping on a node with a different parent shows a red invalid frame + on release the message only sibling sorting is supported.
//   4. viewer Not draggable: without edit permission the grip is not rendered.
//   5. Valid sibling drag: dragging onto the upper/lower quarter of a sibling shows a teal before/after line; release submits the order.
//   6. Dragged node subtree collapsed + source row dimmed: while dragging, the subtree of the dragged node collapses (no gap) and the source row fades;
//      overlay follows the pointer without offset (dragging the 2nd/3rd node also aligns with the pointer). Sibling subtrees stay expanded
//      (collapsing siblings would move the dragged node -> overlay offset).
// Note: the @dnd-kit drag source is handled by transform/overlay, the DOM is not updated live; to change live
// preview behaviour use @dnd-kit sortable/transform, do not go back to native HTML5 DnD.
// ============================================================================

const mocks = vi.hoisted(() => ({
  getFMEA: vi.fn(),
  updateFMEA: vi.fn(),
  transitionFMEA: vi.fn(),
  canEdit: vi.fn(),
  warning: vi.fn(),
}));

// @dnd-kit/core mock: capture the DndContext handlers so tests can drive them directly (jsdom cannot really activate
// PointerSensor + collision), stub useDraggable/useDroppable. The tests thus verify our
// drag logic (reorder/marker/collapse/warning); the real @dnd-kit wiring relies on the manual browser checklist.
const dnd = vi.hoisted(() => ({
  onDragStart: null as ((e: any) => void) | null,
  onDragOver: null as ((e: any) => void) | null,
  onDragEnd: null as ((e: any) => void) | null,
  onDragCancel: null as (() => void) | null,
  activeId: null as string | null,
}));

vi.mock("@dnd-kit/core", () => ({
  DndContext: ({ children, onDragStart, onDragOver, onDragEnd, onDragCancel }: any) => {
    dnd.onDragStart = onDragStart;
    dnd.onDragOver = onDragOver;
    dnd.onDragEnd = onDragEnd;
    dnd.onDragCancel = onDragCancel;
    return children;
  },
  DragOverlay: ({ children }: any) => children,
  useDraggable: ({ id }: { id: string }) => ({
    attributes: {},
    listeners: {},
    setNodeRef: () => {},
    setActivatorNodeRef: () => {},
    isDragging: dnd.activeId === id,
  }),
  useDroppable: () => ({ setNodeRef: () => {}, isOver: false, rect: { top: 0, height: 40 } }),
  PointerSensor: function PointerSensor() {},
  useSensor: () => null,
  useSensors: () => null,
  closestCenter: () => null,
}));

vi.mock("antd", async () => {
  const actual = await vi.importActual<typeof import("antd")>("antd");
  return {
    ...actual,
    App: Object.assign(
      ({ children }: { children: React.ReactNode }) => <>{children}</>,
      { useApp: () => ({ message: { warning: mocks.warning, success: vi.fn(), error: vi.fn() }, modal: {}, notification: {} }) }
    ),
  };
});

vi.mock("../../../api/fmea", () => ({
  getFMEA: mocks.getFMEA,
  updateFMEA: mocks.updateFMEA,
  transitionFMEA: mocks.transitionFMEA,
}));

vi.mock("../../../api/specialCharacteristic", () => ({
  syncFromFMEA: vi.fn(),
  getSeverityWarnings: vi.fn().mockResolvedValue({ warnings: [] }),
}));

vi.mock("../../../api/lessonsLearned", () => ({
  getFMEALessons: vi.fn(),
}));

vi.mock("../../../api/graph", () => ({
  getImpactChain: vi.fn(),
  getCauseChain: vi.fn(),
  normalizeGraphData: vi.fn((data) => data),
}));

vi.mock("../../../api/changeImpact", () => ({
  analyzeChangeImpact: vi.fn(),
}));

vi.mock("../../../store/authStore", () => ({
  useAuthStore: (selector: (s: { user: unknown }) => unknown) => selector({ user: { user_id: "u1", role_key: "admin" } }),
}));

vi.mock("../../../hooks/usePermission", () => ({
  usePermission: () => ({
    canEdit: mocks.canEdit,
    canApprove: () => true,
  }),
}));

vi.mock("../../../hooks/useCollaboration", () => ({
  useCollaboration: () => ({
    activeUsers: [],
    startEditing: vi.fn(),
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
vi.mock("../../../components/version/VersionHistoryTab", () => ({ default: () => <div data-testid="version-history" /> }));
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
vi.mock("../../../components/change-impact", () => ({
  ImpactReportPanel: () => <div data-testid="impact-report" />,
}));
vi.mock("../../../components/collaboration", () => ({
  CollaborationBar: () => <div data-testid="collaboration-bar" />,
  ActiveUserIndicator: () => <div data-testid="active-user" />,
  ConflictResolutionModal: ({ visible, diff, onForceSave }: { visible: boolean; diff: { nodeChanges: Array<{ field?: string }>; conflictingFields: Array<{ field?: string }> } | null; onForceSave: () => void }) => visible ? (
    <div data-testid="conflict-resolution">
      {diff?.nodeChanges.map((change, index) => <span key={index}>{change.field}</span>)}
      {diff?.conflictingFields.map((change, index) => <span key={`conflict-${index}`}>conflict:{change.field}</span>)}
      <button onClick={onForceSave}>force-save</button>
    </div>
  ) : null,
}));
vi.mock("../../../components/design", () => ({
  PageShell: ({ children, title, extra, actions }: { children: React.ReactNode; title?: React.ReactNode; extra?: React.ReactNode; actions?: React.ReactNode }) => (
    <div>
      <h1>{title}</h1>
      <div>{extra}</div>
      <div>{actions}</div>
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
  useTranslation: () => ({
    t: (key: string) => key,
  }),
}));

const Z = { severity: 0, occurrence: 0, detection: 0 };

function makeDoc(fmeaType: "PFMEA" | "DFMEA", stepFuncClass: string, fmClass: string): FMEADocument {
  // PFMEA: ProcessStepFunction carries classification (CC/SC); FailureMode.classification empty.
  // DFMEA: FailureMode carries classification (Filter Code); ProcessStepFunction has none.
  const psf: GraphNode = {
    id: "psf", type: "ProcessStepFunction", name: "Accurate placement",
    classification: fmeaType === "PFMEA" ? stepFuncClass : "", ...Z,
  } as GraphNode;
  const fm: GraphNode = {
    id: "fm", type: "FailureMode", name: "Placement offset",
    classification: fmClass, ...Z,
  } as GraphNode;
  const nodes: GraphNode[] = [
    { id: "ps", type: "ProcessStep", name: "Placement", process_number: "OP10", ...Z } as GraphNode,
    psf,
    fm,
    { id: "fe", type: "FailureEffect", name: "Function loss", severity: 8 } as GraphNode,
    { id: "fc", type: "FailureCause", name: "Nozzle wear", occurrence: 4 } as GraphNode,
    { id: "pc", type: "PreventionControl", name: "Calibration" } as GraphNode,
    { id: "dc", type: "DetectionControl", name: "AOI", detection: 3 } as GraphNode,
  ];
  const edges: GraphEdge[] = [
    { source: "ps", target: "psf", type: "HAS_FUNCTION" },
    { source: "psf", target: "fm", type: "HAS_FAILURE_MODE" },
    { source: "fm", target: "fe", type: "EFFECT_OF" },
    { source: "fc", target: "fm", type: "CAUSE_OF" },
    { source: "fc", target: "pc", type: "PREVENTED_BY" },
    { source: "fc", target: "dc", type: "DETECTED_BY" },
  ];
  return {
    fmea_id: "fmea-1",
    document_no: `${fmeaType}-1`,
    title: `${fmeaType} doc`,
    fmea_type: fmeaType,
    product_line_code: "DC-DC-100",
    status: "approved",
    lock_version: 1,
    graph_data: { nodes, edges, wizardScope: { wizard_completed: true } },
  } as unknown as FMEADocument;
}

function renderEditor(initialEntry = "/fmea/fmea-1") {
  return render(
    <App>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path="/fmea/:id" element={<FMEAEditorPage />} />
          <Route path="/fmea/wizard/:id" element={<div data-testid="dfmea-wizard-page">DFMEA Wizard</div>} />
          <Route path="/fmea/pfmea-wizard/:id" element={<div data-testid="pfmea-wizard-page">PFMEA Wizard</div>} />
        </Routes>
      </MemoryRouter>
    </App>,
  );
}

describe("FMEAEditorPage Class column", () => {
  beforeEach(() => {
    // Default: admin can edit.
    // (mocks.canEdit is the hoisted vi.fn() from the copied harness.)
    mocks.canEdit.mockReturnValue(true);
    mocks.getFMEA.mockReset();
    mocks.updateFMEA.mockReset();
  });

  it("PFMEA: Class column is read-only and shows CC from ProcessStepFunction.classification", async () => {
    mocks.getFMEA.mockResolvedValue(makeDoc("PFMEA", "CC", ""));
    renderEditor();
    await waitFor(() => expect(mocks.getFMEA).toHaveBeenCalled());
    // The PFMEA Class cell renders a read-only Tag with the aggregated label 'CC'.
    // (FailureMode.classification is '' here, so the old code would have shown '-' — this asserts the new behavior.)
    await waitFor(() => {
      expect(screen.getAllByText("CC").length).toBeGreaterThan(0);
    });
  });

  it("PFMEA: legacy docs fallback to FailureMode.classification when ProcessStepFunction has none", async () => {
    mocks.getFMEA.mockResolvedValue(makeDoc("PFMEA", "", "CC"));
    renderEditor();
    await waitFor(() => expect(mocks.getFMEA).toHaveBeenCalled());
    await waitFor(() => {
      expect(screen.getAllByText("CC").length).toBeGreaterThan(0);
    });
  });

  it("PFMEA: an explicit empty collection suppresses the legacy CC tag", async () => {
    const doc = makeDoc("PFMEA", "CC", "");
    const stepFunction = doc.graph_data.nodes.find((node) => node.id === "psf")!;
    stepFunction.characteristics = [];
    mocks.getFMEA.mockResolvedValue(doc);
    renderEditor();

    await waitFor(() => expect(screen.getAllByText("-").length).toBeGreaterThan(0));
    expect(screen.queryByText("CC")).toBeNull();
  });

  it("PFMEA: a structured CC renders even without a legacy function classification", async () => {
    const doc = makeDoc("PFMEA", "", "");
    const stepFunction = doc.graph_data.nodes.find((node) => node.id === "psf")!;
    stepFunction.characteristics = [{
      id: "product-cc", kind: "product", name: "Placement offset", specification: null,
      unit: null, classification: "CC", reference: null, related_product_characteristic_ids: [],
    }];
    mocks.getFMEA.mockResolvedValue(doc);
    renderEditor();

    await waitFor(() => expect(screen.getAllByText("CC").length).toBeGreaterThan(0));
  });

  it("shows a remote structured-characteristic change in the 409 conflict view before force save", async () => {
    const base = makeDoc("PFMEA", "", "");
    const baseFunction = base.graph_data.nodes.find((node) => node.id === "psf")!;
    baseFunction.characteristics = [];
    const latest: FMEADocument = {
      ...base,
      graph_data: {
        ...base.graph_data,
        nodes: base.graph_data.nodes.map((node) => node.id === "psf" ? {
          ...node,
          characteristics: [{
            id: "remote-product", kind: "product", name: "Placement offset", specification: "≤0.05",
            unit: "mm", classification: "CC", reference: null, related_product_characteristic_ids: [],
          }],
        } : node),
      },
    };
    mocks.getFMEA.mockResolvedValueOnce(base).mockResolvedValueOnce(latest);
    mocks.updateFMEA.mockRejectedValueOnce({
      response: { status: 409, data: { detail: { conflict: { latest_lock_version: 7 } } } },
    }).mockResolvedValueOnce(latest);
    renderEditor();

    await waitFor(() => expect(screen.getByDisplayValue("Accurate placement")).toBeInTheDocument());
    fireEvent.change(screen.getByDisplayValue("Accurate placement"), { target: { value: "Accurate placement" } });
    fireEvent.click(screen.getByRole("button", { name: /actions\.save/i }));

    await waitFor(() => expect(screen.getByTestId("conflict-resolution")).toHaveTextContent("characteristics"));
    fireEvent.click(screen.getByRole("button", { name: "force-save" }));
    await waitFor(() => expect(mocks.updateFMEA).toHaveBeenCalledTimes(2));
    expect(mocks.updateFMEA.mock.calls[1][1].confirmed_latest_lock_version).toBe(7);
  });

  it("marks concurrent structured-characteristic edits in the 409 conflict display", async () => {
    const base = makeDoc("PFMEA", "", "");
    const baseFunction = base.graph_data.nodes.find((node) => node.id === "psf")!;
    baseFunction.characteristics = [];
    const latest: FMEADocument = {
      ...base,
      graph_data: {
        ...base.graph_data,
        nodes: base.graph_data.nodes.map((node) => node.id === "psf" ? {
          ...node,
          characteristics: [{
            id: "remote-product", kind: "product", name: "Placement offset", specification: "≤0.05",
            unit: "mm", classification: "CC", reference: null, related_product_characteristic_ids: [],
          }],
        } : node),
      },
    };
    mocks.getFMEA.mockResolvedValueOnce(base).mockResolvedValueOnce(latest);
    mocks.updateFMEA.mockRejectedValueOnce({
      response: { status: 409, data: { detail: { conflict: { latest_lock_version: 8 } } } },
    });
    renderEditor();

    await screen.findByText("Add Product characteristic");
    fireEvent.click(screen.getByText("Add Product characteristic"));
    fireEvent.change(screen.getByLabelText("Characteristic name"), { target: { value: "Local offset" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm characteristic" }));
    fireEvent.click(screen.getByRole("button", { name: /actions\.save/i }));

    await waitFor(() => expect(screen.getByTestId("conflict-resolution")).toHaveTextContent("conflict:characteristics"));
  });

  it("PFMEA: shows '-' when no CC and no SC", async () => {
    mocks.getFMEA.mockResolvedValue(makeDoc("PFMEA", "", ""));
    renderEditor();
    await waitFor(() => expect(mocks.getFMEA).toHaveBeenCalled());
    // No CC/SC tag content; aggregateSpecialCharacteristic returns '-'. Assert a '-' cell is present
    // and no 'CC'/'SC' tag is rendered for the class column.
    await waitFor(() => {
      // the read-only branch renders a Tag with label '-'
      expect(screen.getAllByText("-").length).toBeGreaterThan(0);
    });
    expect(screen.queryByText("CC")).toBeNull();
    expect(screen.queryByText("SC")).toBeNull();
  });

  it("PFMEA: incomplete draft redirects to PFMEA wizard and does not render editor table", async () => {
    const pfmeaDraft: FMEADocument = {
      ...makeDoc("PFMEA", "", ""),
      status: "draft",
      graph_data: { nodes: [], edges: [], wizardScope: { wizard_completed: false } },
    } as unknown as FMEADocument;
    mocks.getFMEA.mockResolvedValue(pfmeaDraft);
    renderEditor("/fmea/fmea-1");
    await waitFor(() => expect(mocks.getFMEA).toHaveBeenCalled());
    await waitFor(() => {
      expect(screen.getByTestId("pfmea-wizard-page")).toBeInTheDocument();
    });
    expect(screen.queryByTestId("dfmea-structure-tree")).toBeNull();
    expect(screen.queryByTestId("parameter-diagram")).toBeNull();
  });

  it("DFMEA: incomplete draft redirects to DFMEA wizard and does not render editor table", async () => {
    const dfmeaDraft: FMEADocument = {
      ...makeDoc("DFMEA", "", ""),
      status: "draft",
      graph_data: { nodes: [], edges: [], wizardScope: { wizard_completed: false } },
    } as unknown as FMEADocument;
    mocks.getFMEA.mockResolvedValue(dfmeaDraft);
    renderEditor("/fmea/fmea-1");
    await waitFor(() => expect(mocks.getFMEA).toHaveBeenCalled());
    await waitFor(() => {
      expect(screen.getByTestId("dfmea-wizard-page")).toBeInTheDocument();
    });
    expect(screen.queryByTestId("dfmea-structure-tree")).toBeNull();
    expect(screen.queryByTestId("parameter-diagram")).toBeNull();
  });

  it("DFMEA: Filter Code column unchanged (editable Select bound to FailureMode.classification)", async () => {
    // DFMEA: classification lives on FailureMode; the Select must still be present and editable.
    mocks.getFMEA.mockResolvedValue(makeDoc("DFMEA", "", "CC"));
    renderEditor();
    await waitFor(() => expect(mocks.getFMEA).toHaveBeenCalled());
    // The DFMEA branch renders the Select (role=combobox) with the CC option.
    await waitFor(() => {
      expect(screen.getAllByRole("combobox").length).toBeGreaterThan(0);
    });
    // And the Select's CC option is selectable (Filter Code still editable on FailureMode).
    expect(screen.getAllByText("CC").length).toBeGreaterThan(0);
  });

  it("save preserves wizardScope in graph_data payload (N4)", async () => {
    // Doc completed the wizard → its graph_data carries wizardScope with 5T fields.
    const wizardScope = {
      wizard_completed: true,
      team: "Quality team",
      timeframe: "2026-Q3",
      tool: "SMT Production line",
      task: "Placement process",
      trend: "none",
    };
    const doc = makeDoc("PFMEA", "CC", "");
    doc.graph_data = { ...doc.graph_data, wizardScope };
    mocks.getFMEA.mockResolvedValue(doc);
    mocks.updateFMEA.mockResolvedValue(doc);
    renderEditor();
    await waitFor(() => expect(mocks.getFMEA).toHaveBeenCalled());
    // Wait for editor table to render before saving.
    await waitFor(() => expect(screen.getAllByText("CC").length).toBeGreaterThan(0));

    fireEvent.click(screen.getByRole("button", { name: /actions\.save/i }));

    await waitFor(() => expect(mocks.updateFMEA).toHaveBeenCalled());
    const [, payload] = mocks.updateFMEA.mock.calls[0];
    expect(payload.graph_data.wizardScope).toEqual(wizardScope);
    expect(payload.graph_data.nodes).toBeDefined();
    expect(payload.graph_data.edges).toBeDefined();
  });
});
