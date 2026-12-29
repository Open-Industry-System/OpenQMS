import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { App, ConfigProvider } from "antd";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactElement } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import { getFMEA, updateFMEA } from "../../../api/fmea";
import type { FMEADocument, GraphData } from "../../../types";
import { buildRows } from "../../../utils/fmeaTable";
import { getStructureRowHeaderOrder, reorderStructureSiblings } from "../../../utils/structureTree";
import FMEAEditorPage from "./FMEAEditorPage";
import PFMEAWizardPage from "./PFMEAWizardPage";

vi.mock("../../../api/fmea", () => ({ getFMEA: vi.fn(), updateFMEA: vi.fn() }));
vi.mock("../../../api/specialCharacteristic", () => ({
  getSeverityWarnings: async () => [],
  syncFromFMEA: async () => {},
}));
vi.mock("../../../api/collaboration", () => ({
  getActiveUsers: async () => ({ users: [] }), heartbeat: async () => {}, leaveSession: async () => {},
}));
vi.mock("../../../hooks/usePermission", () => ({
  usePermission: () => ({ canView: () => true, canEdit: () => true, canApprove: () => false }),
}));
vi.mock("../../../components/graph", () => ({
  GraphCanvas: () => null, GraphToolbar: () => null, NodeDetailDrawer: () => null, GraphLegend: () => null,
}));

const causeA = "导向套磨损使密封圈偏斜";
const causeB = "返工时密封圈受力不均";
const pumpFixture = resolve(__dirname, "../../../../../backend/tests/fmea/fixtures/pfmea-pump.json");

function pumpDraft(): FMEADocument {
  const graph_data: GraphData = JSON.parse(readFileSync(pumpFixture, "utf8"));
  return {
    fmea_id: "pump", document_no: "PFMEA-PV42", fmea_type: "PFMEA", title: "PV-42 泵体装配",
    product_line_code: "PV", status: "draft", version: 1, lock_version: 1,
    approved_at: null, approved_by: null, created_at: "", updated_at: "", created_by: null,
    graph_data,
  };
}

function fmeaRoute(page: ReactElement, visit: string) {
  return (
    <App key={visit}>
      <MemoryRouter initialEntries={["/fmea/pump"]}>
        <Routes><Route path="/fmea/:id" element={page} /></Routes>
      </MemoryRouter>
    </App>
  );
}

function editorVisit(visit: string) {
  return (
    <ConfigProvider theme={{ token: { motion: false } }}>
      {fmeaRoute(<FMEAEditorPage />, visit)}
    </ConfigProvider>
  );
}

async function openRiskAnalysis() {
  const wizard = within(render(fmeaRoute(<PFMEAWizardPage />, "wizard")).container);
  fireEvent.click(await wizard.findByText("Risk Analysis"));
  const rowA = within((await wizard.findByText(causeA, { selector: "td" })).closest("tr")!);
  return { wizard, rowA };
}

beforeEach(() => vi.resetAllMocks());

it("PF-03 重排 OP20 后，工序与编辑器风险行顺序一致并保留工序关联", () => {
  const { nodes, edges } = pumpDraft().graph_data;
  const moved = reorderStructureSiblings({
    nodes, edges, dragNodeId: "op20", dropNodeId: "op30", dropPosition: "after",
  });
  expect(moved.changed).toBe(true);
  expect(moved.edges.filter(({ source, type }) => source === "pump" && type === "HAS_PROCESS_STEP")
    .map(({ target }) => target)).toEqual(["op10", "op30", "op20"]);
  expect(moved.edges).toContainEqual({ source: "op20", type: "HAS_WORK_ELEMENT", target: "machine" });

  const rowOrder = getStructureRowHeaderOrder(moved.nodes, moved.edges);
  const rows = buildRows(moved.nodes, moved.edges, rowOrder);
  expect(rows.map(({ functionNodeId, failureCauseNodeId }) => [functionNodeId, failureCauseNodeId]))
    .toEqual([
      ["op10-function", "op10-cause"], ["op30-function", "op30-cause"],
      ["op20-function", "cause-a"], ["op20-function", "cause-b"],
    ]);
});

it("PF-04 删除人员起因并保存重开，保留设备起因及两条链共享的后果", { timeout: 12_000 }, async () => {
  let doc = pumpDraft();
  // Keep the process structure, including the OP30 detection reference, while rendering only the chains under test.
  const otherRiskNodes = new Set([
    "op10-mode", "op10-effect", "op10-cause", "op10-pc", "op10-dc",
    "op30-mode", "op30-effect", "op30-cause", "op30-pc", "op30-dc",
  ]);
  doc.graph_data.nodes = doc.graph_data.nodes.filter(({ id }) => !otherRiskNodes.has(id));
  doc.graph_data.edges = doc.graph_data.edges.filter(({ source, target }) =>
    !otherRiskNodes.has(source) && !otherRiskNodes.has(target),
  );
  vi.mocked(getFMEA).mockImplementation(async () => structuredClone(doc));
  vi.mocked(updateFMEA).mockImplementation(async (_, changes) => {
    doc = { ...doc, ...structuredClone(changes) };
    return structuredClone(doc);
  });
  // The mocked request resolves immediately. Flush the editor render before querying the risk table.
  const visit = await act(async () => render(editorVisit("initial")));
  const editor = within(visit.container);
  const rowA = within(editor.getByDisplayValue(causeA).closest("tr")!);
  const rowB = within(editor.getByDisplayValue(causeB).closest("tr")!);
  expect(rowA.getByDisplayValue("换班点检")).toBeInTheDocument();
  expect(rowA.getByDisplayValue("OP30 下线气密试验")).toBeInTheDocument();
  expect(rowA.getByText("160")).toBeInTheDocument();
  expect(rowB.getByDisplayValue("返工压装标准作业")).toBeInTheDocument();
  expect(rowB.getByDisplayValue("返工后复检")).toBeInTheDocument();
  expect(rowB.getByText("64")).toBeInTheDocument();

  fireEvent.click(rowB.getByRole("button", { name: "Delete Failure Cause" }));
  const confirmation = screen.getByText("Confirm delete this row?").closest<HTMLElement>(".ant-popconfirm")!;
  fireEvent.click(within(confirmation).getByRole("button", { name: "OK" }));
  const actions = within(visit.container.querySelector<HTMLElement>(".qf-page__actions")!);
  await act(async () => {
    fireEvent.click(actions.getByRole("button", { name: /save$/i }));
  });
  expect(updateFMEA).toHaveBeenCalledOnce();

  // A new route visit reloads the saved graph in the same test-owned root.
  await act(async () => visit.rerender(editorVisit("reopened")));
  const surviving = within(editor.getByDisplayValue(causeA).closest("tr")!);
  expect(surviving.getByDisplayValue("OP30 下线气密试验")).toBeInTheDocument();
  expect(surviving.getByText("160")).toBeInTheDocument();
  expect(editor.queryByDisplayValue(causeB)).not.toBeInTheDocument();
  expect(doc.graph_data.nodes.find(({ id }) => id === "effect")).toMatchObject({
    severity_plant: 5, severity_customer: 8, severity_user: 6,
  });
  expect(doc.graph_data.edges).toContainEqual({ source: "mode", type: "EFFECT_OF", target: "effect" });
  expect(doc.graph_data.nodes.find(({ id }) => id === "dc-a")).toMatchObject({ process_step_id: "op30" });
});

it("PF-05 三方影响为 5、8、6 时综合 S=8，调整 O 或 D 不改变严重度", async () => {
  vi.mocked(getFMEA).mockResolvedValue(pumpDraft());
  const { rowA, wizard } = await openRiskAnalysis();
  const rowB = within(wizard.getByText(causeB, { selector: "td" }).closest("tr")!);
  expect(rowA.getByRole("button", { name: "severity 8" })).toBeInTheDocument();
  expect(rowB.getByRole("button", { name: "severity 8" })).toBeInTheDocument();

  fireEvent.click(rowA.getByRole("button", { name: "severity 8" }));
  for (const [label, value] of [["Plant Severity", 5], ["Customer Severity", 8], ["End User Severity", 6]] as const) {
    const field = await screen.findByText(label);
    expect(within(field).getByRole("spinbutton")).toHaveValue(String(value));
  }
  const [occurrence, detection] = rowA.getAllByRole("spinbutton");
  fireEvent.change(occurrence, { target: { value: "2" } });
  expect(rowA.getByRole("button", { name: "severity 8" })).toBeInTheDocument();
  fireEvent.change(detection, { target: { value: "3" } });
  expect(rowA.getByRole("button", { name: "severity 8" })).toBeInTheDocument();
  expect(rowA.getByText(/^L$/)).toBeInTheDocument();
  expect(rowB.getByRole("button", { name: "severity 8" })).toBeInTheDocument();

  const customer = within(screen.getByText("Customer Severity")).getByRole("spinbutton");
  fireEvent.change(customer, { target: { value: "4" } });
  expect(rowA.getByRole("button", { name: "severity 6" })).toBeInTheDocument();
  expect(rowB.getByRole("button", { name: "severity 6" })).toBeInTheDocument();
});

it("PF-06/PF-07 同一链初评为 M，仍应显示优化措施与验证后 L", async () => {
  vi.mocked(getFMEA).mockResolvedValue(pumpDraft());
  const { rowA, wizard } = await openRiskAnalysis();
  expect(rowA.getByText(/^M$/)).toBeInTheDocument();

  fireEvent.click(wizard.getByText("Optimization"));
  const updatedAP = await wizard.findByText("Re-evaluated AP");
  expect(within(updatedAP.closest(".ant-space")!).getByText(/^L$/)).toBeInTheDocument();
});

it("PF-05 客户影响待核实或缺依据时不评分，记录无影响依据后使用其余影响", async () => {
  const doc = pumpDraft();
  vi.mocked(getFMEA).mockResolvedValue(doc);
  vi.mocked(updateFMEA).mockResolvedValue(doc);
  const { rowA } = await openRiskAnalysis();
  expect(rowA.getByText("160")).toBeInTheDocument();
  fireEvent.click(rowA.getByRole("button", { name: "severity 8" }));

  const customer = await screen.findByRole("combobox", { name: "Customer Severity assessment" });
  const openCustomerDecisions = () => fireEvent.mouseDown(customer.closest(".ant-select")!.querySelector(".ant-select-selector")!);
  openCustomerDecisions();
  fireEvent.click(await screen.findByText("Pending verification"));
  expect(rowA.getByRole("button", { name: "severity unrated" })).toBeInTheDocument();
  expect(rowA.queryByText("160")).toBeNull();
  expect(rowA.queryByText(/^M$/)).toBeNull();

  openCustomerDecisions();
  fireEvent.click(await screen.findByText("No impact"));
  expect(rowA.getByRole("button", { name: "severity unrated" })).toBeInTheDocument();
  fireEvent.change(screen.getByRole("textbox", { name: "Customer Severity evidence" }), { target: { value: "PV-CR-04" } });
  expect(rowA.getByRole("button", { name: "severity 6" })).toBeInTheDocument();
  expect(rowA.getByText("120")).toBeInTheDocument();
  expect(rowA.getByText(/^L$/)).toBeInTheDocument();
  await waitFor(() => expect(updateFMEA).toHaveBeenCalledWith("pump", expect.objectContaining({
    graph_data: expect.objectContaining({ nodes: expect.arrayContaining([expect.objectContaining({
      id: "effect", severity: 6, effect_assessments: expect.objectContaining({
        customer: { status: "no_impact", evidence: "PV-CR-04" },
      }),
    })]) }),
  })));
});

it("PF-06 已验证的复评按复评 O/D 读取，严重度沿用初评 S", async () => {
  const doc = pumpDraft();
  const cause = doc.graph_data.nodes.find(({ id }) => id === "cause-a")!;
  const action = doc.graph_data.nodes.find(({ id }) => id === "action-a")!;
  cause.occurrence = 6;
  delete action.revised_severity;
  vi.mocked(getFMEA).mockResolvedValue(doc);

  const { rowA, wizard } = await openRiskAnalysis();
  expect(rowA.getByText(/^H$/)).toBeInTheDocument();
  fireEvent.click(wizard.getByText("Optimization"));
  const updatedAP = await wizard.findByText("Re-evaluated AP");
  expect(within(updatedAP.closest(".ant-space")!).getByText(/^L$/)).toBeInTheDocument();
});
