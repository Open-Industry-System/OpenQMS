import { describe, it, expect, vi, beforeEach, afterAll } from "vitest";
import { render, screen, fireEvent, waitFor, configure } from "@testing-library/react";
configure({ testIdAttribute: "data-e2e" }); // production components use data-e2e (plan Global Constraint); switch Testing Library testIdAttribute
afterAll(() => configure({ testIdAttribute: "data-testid" })); // reset to default to avoid leaking into later test files under non-default vitest isolation
import { App, ConfigProvider } from "antd";
import { MemoryRouter } from "react-router-dom";
import D7RecPanel from "./D7RecPanel";

const mockNavigate = vi.fn();
vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual<typeof import("react-router-dom")>("react-router-dom");
  return { ...actual, useNavigate: () => mockNavigate };
});

vi.mock("../../api/capa", () => ({
  getD7Recommendations: vi.fn().mockResolvedValue({ recommendations: [
    { fmea_id: "f1", fmea_document_no: "PFMEA-1", failure_mode_node_id: "fm1", failure_mode_name: "Cold solder joint",
      failure_cause_node_id: "c1", failure_cause_name: "Parameter drift",
      prevention_control_node_id: null, prevention_control_name: null,
      match_source: "linked", match_reason: "r", related_d4_keywords: [], suggested_prevention: null },
  ] }),
  recordD7Action: vi.fn().mockResolvedValue({ action_id: "a1", action: "confirmed" }),
  listD7Actions: vi.fn().mockResolvedValue([]),
  autoFillD7: vi.fn().mockResolvedValue({ action_id: "a2", prevention_control_node_id: "ctrl", prevention_control_name_after: "Monitoring", is_new_control: true }),
}));

import { getD7Recommendations, recordD7Action, autoFillD7, listD7Actions } from "../../api/capa";

const renderPanel = (props = {}) => render(
  <ConfigProvider><App><MemoryRouter>
    <D7RecPanel capaId="c1" d5Correction="Monitoring" onConfirmationChange={vi.fn()} {...props} />
  </MemoryRouter></App></ConfigProvider>
);

beforeEach(() => vi.clearAllMocks());

describe("D7RecPanel", () => {
  it("renders recommendations with d7-confirm/d7-skip/d7-auto-fill testids", async () => {
    renderPanel();
    await waitFor(() => expect(screen.getByTestId("d7-node-action-0")).toBeInTheDocument());
    expect(screen.getByTestId("d7-confirm")).toBeInTheDocument();
    expect(screen.getByTestId("d7-skip")).toBeInTheDocument();
    expect(screen.getByTestId("d7-auto-fill")).toBeInTheDocument();
  });

  it("records confirmed action via endpoint", async () => {
    renderPanel();
    await waitFor(() => expect(screen.queryByTestId("d7-confirm")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("d7-confirm"));
    await waitFor(() => expect(recordD7Action).toHaveBeenCalledWith("c1", expect.objectContaining({
      action: "confirmed", fmea_id: "f1", failure_mode_node_id: "fm1", failure_cause_node_id: "c1",
    }), expect.any(AbortSignal)));
  });

  it("auto-fills via backend endpoint", async () => {
    renderPanel();
    await waitFor(() => expect(screen.queryByTestId("d7-auto-fill")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("d7-auto-fill"));
    await waitFor(() => expect(autoFillD7).toHaveBeenCalledWith("c1", expect.objectContaining({
      fmea_id: "f1", failure_cause_node_id: "c1", match_source: "linked",
    }), expect.any(AbortSignal)));
  });

  it("reloads actions on mount (persistence)", async () => {
    renderPanel();
    await waitFor(() => expect(listD7Actions).toHaveBeenCalledWith("c1", expect.any(AbortSignal)));
  });

  it("deep-links to FMEA graph preferring prevention → cause → mode", async () => {
    renderPanel();
    await waitFor(() => expect(screen.getByTestId("d7-node-action-0")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("d7-jump"));
    expect(mockNavigate).toHaveBeenCalledWith("/fmea/f1?tab=graph&highlightNode=c1");

    mockNavigate.mockClear();
    vi.mocked(getD7Recommendations).mockResolvedValueOnce({
      recommendations: [{
        fmea_id: "f1", fmea_document_no: "PFMEA-1", failure_mode_node_id: "fm1", failure_mode_name: "Cold solder joint",
        failure_cause_node_id: "c1", failure_cause_name: "Parameter drift",
        prevention_control_node_id: "pc1", prevention_control_name: "Poka-yoke fixture",
        match_source: "linked", match_reason: "r", related_d4_keywords: [], suggested_prevention: null,
      }],
    });
    renderPanel();
    await waitFor(() => expect(screen.getAllByTestId("d7-node-action-0").length).toBeGreaterThan(0));
    const jumps = screen.getAllByTestId("d7-jump");
    fireEvent.click(jumps[jumps.length - 1]);
    expect(mockNavigate).toHaveBeenCalledWith("/fmea/f1?tab=graph&highlightNode=pc1");
  });
});
