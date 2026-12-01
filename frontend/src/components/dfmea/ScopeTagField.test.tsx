import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import ScopeTagField from "./ScopeTagField";
import { getRecommendations } from "../../api/recommendation";

vi.mock("../../api/recommendation", () => ({
  getRecommendations: vi.fn(),
}));

const mockedGetRecommendations = vi.mocked(getRecommendations);

const AI_RESPONSE = {
  suggestions: [],
  source: "rule" as const,
  cached: false,
  llm_available: false,
  graph_match_count: 0,
  effective_scope: "current_product_line" as const,
};

function renderField(overrides: Partial<React.ComponentProps<typeof ScopeTagField>> = {}) {
  return render(
    <ScopeTagField
      value=""
      onChange={() => {}}
      presets={["Boundary diagram", "P-diagram", "Interface matrix"]}
      triggerType="dfmea_tool"
      fmeaId="fmea-1"
      context={{ fmea_title: "DC-DC", product_line_code: "DC-DC-100", task: "analysis" }}
      {...overrides}
    />,
  );
}

describe("ScopeTagField", () => {
  beforeEach(() => mockedGetRecommendations.mockReset());

  it("renders unselected preset quick-add chips", () => {
    renderField();
    expect(screen.getByText("+ Boundary diagram")).toBeInTheDocument();
    expect(screen.getByText("+ P-diagram")).toBeInTheDocument();
    expect(screen.getByText("+ Interface matrix")).toBeInTheDocument();
  });

  it("hides a preset chip once selected and calls onChange to add", () => {
    const onChange = vi.fn();
    renderField({ onChange });
    fireEvent.click(screen.getByText("+ Boundary diagram"));
    expect(onChange).toHaveBeenCalledWith("Boundary diagram");
  });

  it("does not show a chip for an already-selected preset", () => {
    renderField({ value: "Boundary diagram" });
    expect(screen.queryByText("+ Boundary diagram")).not.toBeInTheDocument();
    expect(screen.getByText("+ P-diagram")).toBeInTheDocument();
  });

  it("AI button fetches suggestions and renders purple AI chips", async () => {
    mockedGetRecommendations.mockResolvedValueOnce({
      ...AI_RESPONSE,
      suggestions: [{ name: "Fault tree analysis(FTA)", confidence: 0.8, source: "llm", explanation: "" }],
      source: "hybrid",
      llm_available: true,
    });
    renderField();
    fireEvent.click(screen.getByTestId("scope-ai-btn"));
    await waitFor(() => expect(mockedGetRecommendations).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByText("Fault tree analysis(FTA)")).toBeInTheDocument());
  });

  it("clicking an AI chip adds it via onChange", async () => {
    mockedGetRecommendations.mockResolvedValueOnce({
      ...AI_RESPONSE,
      suggestions: [{ name: "Design review", confidence: 0.7, source: "llm", explanation: "" }],
      source: "hybrid",
      llm_available: true,
    });
    const onChange = vi.fn();
    renderField({ onChange });
    fireEvent.click(screen.getByTestId("scope-ai-btn"));
    await waitFor(() => expect(screen.getByText("Design review")).toBeInTheDocument());
    fireEvent.click(screen.getByText("Design review"));
    expect(onChange).toHaveBeenCalledWith("Design review");
  });

  it("does not render AI chips when AI returns empty", async () => {
    mockedGetRecommendations.mockResolvedValueOnce(AI_RESPONSE);
    renderField();
    fireEvent.click(screen.getByTestId("scope-ai-btn"));
    await waitFor(() => expect(mockedGetRecommendations).toHaveBeenCalled());
    expect(screen.queryByText("Fault tree analysis(FTA)")).not.toBeInTheDocument();
  });

  it("does not render AI chips when the call rejects", async () => {
    mockedGetRecommendations.mockRejectedValueOnce(new Error("boom"));
    renderField();
    fireEvent.click(screen.getByTestId("scope-ai-btn"));
    await waitFor(() => expect(mockedGetRecommendations).toHaveBeenCalled());
    expect(screen.queryByText("Fault tree analysis(FTA)")).not.toBeInTheDocument();
  });

  it("passes trigger_type, scope and include_graph:true to getRecommendations", async () => {
    mockedGetRecommendations.mockResolvedValueOnce(AI_RESPONSE);
    renderField({ triggerType: "dfmea_trend" });
    fireEvent.click(screen.getByTestId("scope-ai-btn"));
    await waitFor(() => expect(mockedGetRecommendations).toHaveBeenCalled());
    const arg = mockedGetRecommendations.mock.calls[0][1];
    expect(arg.trigger_type).toBe("dfmea_trend");
    expect(arg.scope).toBe("current_product_type");
    // graph is required_retriever: wizard scope suggestions must query the graph too, aligned with SmartSuggestionDropdown
    expect(arg.include_graph).toBe(true);
  });
});
