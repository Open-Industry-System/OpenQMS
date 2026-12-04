import { App } from "antd";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { expect, it, vi } from "vitest";
import { getFMEA, updateFMEA } from "../../../api/fmea";
import type { FMEADocument, GraphEdge, GraphNode } from "../../../types";
import FMEAEditorPage from "./FMEAEditorPage";
import DFMEAWizardPage from "./DFMEAWizardPage";

vi.mock("../../../api/fmea", () => ({ getFMEA: vi.fn(), updateFMEA: vi.fn() }));
vi.mock("../../../api/specialCharacteristic", () => ({ getSeverityWarnings: async () => [] }));
vi.mock("../../../api/collaboration", () => ({
  getActiveUsers: async () => ({ users: [] }), heartbeat: async () => {}, leaveSession: async () => {},
}));
vi.mock("../../../hooks/usePermission", () => ({
  usePermission: () => ({ canView: () => true, canEdit: () => true, canApprove: () => false }),
}));
vi.mock("../../../components/graph", () => ({
  GraphCanvas: () => null, GraphToolbar: () => null, NodeDetailDrawer: () => null, GraphLegend: () => null,
}));

function node(id: string, type: string, ratings: Partial<GraphNode> = {}): GraphNode {
  return { id, type, name: id, severity: 0, occurrence: 0, detection: 0, ...ratings };
}

function edge(source: string, type: string, target: string): GraphEdge {
  return { source, type, target };
}

function openPage(page = <FMEAEditorPage />) {
  return render(<App><MemoryRouter initialEntries={["/fmea/pump"]}>
    <Routes><Route path="/fmea/:id" element={page} /></Routes>
  </MemoryRouter></App>);
}

function pumpDraft(): FMEADocument {
  return {
    fmea_id: "pump", fmea_type: "DFMEA", document_no: "DFMEA-PV42", title: "泵体 DFMEA",
    product_line_code: "PV", status: "draft", version: 1, lock_version: 1,
    approved_at: null, approved_by: null, created_at: "", updated_at: "", created_by: null,
    graph_data: {
      wizardScope: { wizard_completed: true },
      result: "修订密封公差后由过程设计复核",
      nodes: [
        node("静密封组件", "Component"), node("密封界面泄漏", "FailureMode"),
        node("返修", "FailureEffect", { severity: 6 }),
        node("客户设备无法保持压力", "FailureEffect", { severity: 8 }),
        node("公差叠加", "FailureCause", { occurrence: 4 }),
        node("材料压缩永久变形过大", "FailureCause", { occurrence: 2 }),
        node("公差分析", "PreventionControl"), node("压力循环", "DetectionControl", { detection: 5 }),
        node("选材规范", "PreventionControl"), node("热老化试验", "DetectionControl", { detection: 4 }),
      ],
      edges: [
        edge("静密封组件", "HAS_FAILURE_MODE", "密封界面泄漏"),
        edge("密封界面泄漏", "EFFECT_OF", "返修"), edge("密封界面泄漏", "EFFECT_OF", "客户设备无法保持压力"),
        edge("公差叠加", "CAUSE_OF", "密封界面泄漏"), edge("材料压缩永久变形过大", "CAUSE_OF", "密封界面泄漏"),
        edge("公差叠加", "PREVENTED_BY", "公差分析"), edge("公差叠加", "DETECTED_BY", "压力循环"),
        edge("材料压缩永久变形过大", "PREVENTED_BY", "选材规范"), edge("材料压缩永久变形过大", "DETECTED_BY", "热老化试验"),
      ],
    },
  };
}

it("DF-04 删除材料起因并重开草稿，保留公差起因、两个共享后果和正确的控制", async () => {
  let doc = pumpDraft();
  vi.mocked(getFMEA).mockImplementation(async () => structuredClone(doc));
  vi.mocked(updateFMEA).mockImplementation(async (_, update) => {
    doc = structuredClone({ ...doc, ...update });
    return doc;
  });
  const firstVisit = openPage();
  const causeA = await screen.findByDisplayValue("公差叠加");
  const rowA = within(causeA.closest("tr")!);
  const rowB = within(screen.getByDisplayValue("材料压缩永久变形过大").closest("tr")!);
  expect(rowA.getByDisplayValue("8")).toBeInTheDocument(); // Shared severity cell spans both causes.
  expect(rowA.getByDisplayValue("返修")).toBeInTheDocument();
  expect(rowA.getByDisplayValue("客户设备无法保持压力")).toBeInTheDocument();
  expect(rowA.getByDisplayValue("公差分析")).toBeInTheDocument();
  expect(rowA.getByDisplayValue("压力循环")).toBeInTheDocument();
  expect(rowB.getByDisplayValue("选材规范")).toBeInTheDocument();
  expect(rowB.getByDisplayValue("热老化试验")).toBeInTheDocument();
  expect(rowA.getByText("160")).toBeInTheDocument(); // 8 × 4 × 5
  expect(rowB.getByText("64")).toBeInTheDocument(); // 8 × 2 × 4

  fireEvent.click(rowB.getByRole("button", { name: "Delete Failure Cause" }));
  fireEvent.click(await screen.findByRole("button", { name: "OK" }));
  fireEvent.click(screen.getByRole("button", { name: /save/i }));
  await waitFor(() => expect(updateFMEA).toHaveBeenCalledOnce());
  firstVisit.unmount();

  openPage();
  const survivingCause = await screen.findByDisplayValue("公差叠加");
  const remaining = within(survivingCause.closest("tr")!);
  for (const value of ["密封界面泄漏", "返修", "客户设备无法保持压力", "8", "公差分析", "压力循环"]) {
    expect(remaining.getByDisplayValue(value)).toBeInTheDocument();
  }
  expect(remaining.getByText("160")).toBeInTheDocument();
  expect(screen.queryByDisplayValue("材料压缩永久变形过大")).toBeNull();
  const effects = doc.graph_data.nodes.filter(n => n.type === "FailureEffect");
  expect(effects.map(n => [n.name, n.severity])).toEqual([["返修", 6], ["客户设备无法保持压力", 8]]);
  expect(doc.graph_data.result).toBe("修订密封公差后由过程设计复核");
});

it("DF-06 向导对初评和验证后的复评读取各自的 S/O/D", async () => {
  const doc = pumpDraft();
  const graph = doc.graph_data;
  graph.nodes.find(n => n.id === "公差叠加")!.occurrence = 8;
  graph.nodes.push(node("收紧沟槽公差", "RecommendedAction", {
    status: "completed", revised_severity: 8, revised_occurrence: 2, revised_detection: 3,
  }));
  graph.edges.push(edge("公差叠加", "OPTIMIZED_BY", "收紧沟槽公差"));
  vi.mocked(getFMEA).mockResolvedValue(doc);
  openPage(<DFMEAWizardPage />);
  fireEvent.click(await screen.findByText("Risk Analysis (Step 5)"));
  const cause = await screen.findByText("公差叠加");
  expect(within(cause.closest("tr")!).getByText("H")).toBeInTheDocument(); // 8/8/5
  fireEvent.click(screen.getByText("Optimization (Step 6)"));
  const revised = await screen.findByText("Revised S / O / D");
  expect(within(revised.parentElement!).getByText("L")).toBeInTheDocument(); // 8/2/3
});
