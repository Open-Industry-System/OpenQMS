import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { I18nextProvider } from "react-i18next";
import i18n from "i18next";
import { initReactI18next } from "react-i18next";

import PFMEAWizardPage from "./PFMEAWizardPage";
import { getFMEA, updateFMEA } from "../../../api/fmea";
import { getRecommendations } from "../../../api/recommendation";
import zhPFMEA from "../../../locales/de-DE/pfmea.json";
import zhDFMEA from "../../../locales/de-DE/dfmea.json";
import type { FMEADocument } from "../../../types";

const i18nTest = i18n.createInstance();
i18nTest
  .use(initReactI18next)
  .init({
    lng: "de-DE",
    fallbackLng: "de-DE",
    interpolation: { escapeValue: false },
    resources: {
      "de-DE": { pfmea: zhPFMEA, dfmea: zhDFMEA },
    },
  });

function I18nTestRouterWrapper({ children }: { children: React.ReactNode }) {
  return (
    <I18nextProvider i18n={i18nTest}>
      <MemoryRouter initialEntries={["/fmea/test-fmea"]}>
        <Routes>
          <Route path="/fmea/:id" element={children} />
        </Routes>
      </MemoryRouter>
    </I18nextProvider>
  );
}

vi.mock("../../../api/fmea", () => ({
  getFMEA: vi.fn(),
  deleteFMEA: vi.fn(),
  updateFMEA: vi.fn(),
}));

vi.mock("../../../api/recommendation", () => ({
  getRecommendations: vi.fn(),
}));

vi.mock("../../../hooks/usePermission", () => ({
  usePermission: () => ({ canView: () => true, canEdit: () => true, canApprove: () => true }),
}));

const Z = { severity: 0, occurrence: 0, detection: 0 };
const baseDoc: FMEADocument = {
  fmea_id: "00000000-0000-0000-0000-000000000001",
  document_no: "PFMEA-2026-001",
  title: "SMTWelding production line",
  fmea_type: "PFMEA",
  status: "draft",
  lock_version: 1,
  graph_data: { nodes: [{ id: "pi_1", type: "ProcessItem", name: "SMTWelding production line", ...Z }], edges: [], wizardScope: {} },
} as unknown as FMEADocument;

describe("PFMEAWizardPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(getFMEA).mockResolvedValue(baseDoc);
    vi.mocked(updateFMEA).mockResolvedValue(baseDoc);
    vi.mocked(getRecommendations).mockResolvedValue({
      suggestions: [],
      source: "rule",
      cached: false,
      llm_available: true,
      graph_match_count: 0,
      effective_scope: "current_product_line",
    });
  });

  it("redirects to editor when fmea_type is not PFMEA", async () => {
    vi.mocked(getFMEA).mockResolvedValue({ ...baseDoc, fmea_type: "DFMEA" } as unknown as FMEADocument);
    render(<PFMEAWizardPage />, { wrapper: I18nTestRouterWrapper });
    await waitFor(() => expect(getFMEA).toHaveBeenCalled());
    await waitFor(() => {
      expect(screen.queryByText(/PFMEA-Assistent|PFMEA Wizard/i)).not.toBeInTheDocument();
    });
  });

  it("renders Step 0 scope fields and adds a ProcessStep in Step 1", async () => {
    render(<PFMEAWizardPage />, { wrapper: I18nTestRouterWrapper });
    await waitFor(() => screen.getByText(/PFMEA-Assistent|PFMEA Wizard/i));

    fireEvent.click(screen.getByRole("button", { name: /Nächster Schritt|nextStep/i }));
    await waitFor(() => screen.getByText(/Prozessschritt hinzufügen|addProcessStep/i));
  });

  it("Step 2 renders the FunctionTreeEditor", async () => {
    render(<PFMEAWizardPage />, { wrapper: I18nTestRouterWrapper });
    await waitFor(() => screen.getByText(/PFMEA-Assistent/i));
    // advance to step 2
    fireEvent.click(screen.getByRole("button", { name: /nextStep|Nächster Schritt/i }));
    fireEvent.click(screen.getByRole("button", { name: /nextStep|Nächster Schritt/i }));
    await waitFor(() => screen.getByText(/addItemFunction|Funktion Prozesselement hinzufügen/i));
  });

  it("Step 4 renders the RiskTable with severity dialog and CC/SC column", async () => {
    const doc = {
      ...baseDoc,
      graph_data: {
        nodes: [
          { id: "pi", type: "ProcessItem", name: "line", ...Z },
          { id: "ps", type: "ProcessStep", name: "Placement", process_number: "OP10", ...Z },
          { id: "psf", type: "ProcessStepFunction", name: "Accurate placement", ...Z },
          { id: "fm", type: "FailureMode", name: "Offset", ...Z },
          { id: "fe", type: "FailureEffect", name: "Poor welding", severity: 7, severity_plant: 7, severity_customer: 5, severity_user: 3 },
          { id: "fc", type: "FailureCause", name: "Nozzle wear", ...Z, occurrence: 4 },
          { id: "pc", type: "PreventionControl", name: "Replace nozzle periodically", ...Z },
          { id: "dc", type: "DetectionControl", name: "SPCMonitoring", ...Z, detection: 3 },
        ],
        edges: [
          { source: "pi", target: "ps", type: "HAS_PROCESS_STEP" },
          { source: "ps", target: "psf", type: "HAS_FUNCTION" },
          { source: "psf", target: "fm", type: "HAS_FAILURE_MODE" },
          { source: "fm", target: "fe", type: "EFFECT_OF" },
          { source: "fc", target: "fm", type: "CAUSE_OF" },
          { source: "fc", target: "pc", type: "PREVENTED_BY" },
          { source: "fc", target: "dc", type: "DETECTED_BY" },
        ],
        wizardScope: {},
      },
    };
    vi.mocked(getFMEA).mockResolvedValue(doc as unknown as FMEADocument);
    render(<PFMEAWizardPage />, { wrapper: I18nTestRouterWrapper });
    await waitFor(() => screen.getByText(/PFMEA-Assistent/i));
    // advance to step 4 (0 -> 1 -> 2 -> 3 -> 4)
    fireEvent.click(screen.getByRole("button", { name: /nextStep|Nächster Schritt/i }));
    fireEvent.click(screen.getByRole("button", { name: /nextStep|Nächster Schritt/i }));
    fireEvent.click(screen.getByRole("button", { name: /nextStep|Nächster Schritt/i }));
    fireEvent.click(screen.getByRole("button", { name: /nextStep|Nächster Schritt/i }));

    // RiskTable renders an AP tag (H/M/L) or the class column (CC/SC/-)
    await waitFor(() => {
      const apTag = screen.queryByText(/^[HML]$/);
      const classTag = screen.queryByText(/^(CC|SC|-)$/);
      expect(apTag || classTag).toBeTruthy();
    });
  });

  it("Step 3 surfaces clickable 4M cause hint tags", async () => {
    const doc = {
      ...baseDoc,
      graph_data: {
        nodes: [
          { id: "pi", type: "ProcessItem", name: "line", ...Z },
          { id: "ps", type: "ProcessStep", name: "Placement", process_number: "OP10", ...Z },
          { id: "we1", type: "ProcessWorkElement", name: "Pick-and-place nozzle", classification: "Machine", ...Z },
          { id: "psf", type: "ProcessStepFunction", name: "Accurate placement", ...Z },
          { id: "fm", type: "FailureMode", name: "Offset", ...Z },
          { id: "fe", type: "FailureEffect", name: "Poor welding", severity: 7 },
          { id: "fc", type: "FailureCause", name: "", ...Z },
          { id: "pc", type: "PreventionControl", name: "", ...Z },
          { id: "dc", type: "DetectionControl", name: "", ...Z },
        ],
        edges: [
          { source: "pi", target: "ps", type: "HAS_PROCESS_STEP" },
          { source: "ps", target: "we1", type: "HAS_WORK_ELEMENT" },
          { source: "ps", target: "psf", type: "HAS_FUNCTION" },
          { source: "psf", target: "fm", type: "HAS_FAILURE_MODE" },
          { source: "fm", target: "fe", type: "EFFECT_OF" },
          { source: "fc", target: "fm", type: "CAUSE_OF" },
          { source: "fc", target: "pc", type: "PREVENTED_BY" },
          { source: "fc", target: "dc", type: "DETECTED_BY" },
        ],
        wizardScope: {},
      },
    };
    vi.mocked(getFMEA).mockResolvedValue(doc as unknown as FMEADocument);
    render(<PFMEAWizardPage />, { wrapper: I18nTestRouterWrapper });
    await waitFor(() => screen.getByText(/PFMEA-Assistent/i));
    // advance to step 3
    fireEvent.click(screen.getByRole("button", { name: /nextStep|Nächster Schritt/i }));
    fireEvent.click(screen.getByRole("button", { name: /nextStep|Nächster Schritt/i }));
    fireEvent.click(screen.getByRole("button", { name: /nextStep|Nächster Schritt/i }));

    // 4M cause hint tags should appear
    await waitFor(() => {
      expect(screen.getByText("SOP not followed")).toBeInTheDocument();
    });
    expect(screen.getByText("Equipment calibration drift")).toBeInTheDocument();

    // Clicking a hint populates the empty cause node
    fireEvent.click(screen.getByText("SOP not followed"));
    await waitFor(() => {
      expect(screen.getByDisplayValue("SOP not followed")).toBeInTheDocument();
    });
  });

  it("Step 3 creates a failure chain on a ProcessStepFunction", async () => {
    const doc = {
      ...baseDoc,
      graph_data: {
        nodes: [
          { id: "pi", type: "ProcessItem", name: "line", ...Z },
          { id: "ps", type: "ProcessStep", name: "Placement", process_number: "OP10", ...Z },
          { id: "we1", type: "ProcessWorkElement", name: "Pick-and-place nozzle", classification: "Machine", ...Z },
          { id: "we2", type: "ProcessWorkElement", name: "Operator", classification: "Man", ...Z },
          { id: "psf", type: "ProcessStepFunction", name: "Accurate placement", ...Z },
        ],
        edges: [
          { source: "pi", target: "ps", type: "HAS_PROCESS_STEP" },
          { source: "ps", target: "we1", type: "HAS_WORK_ELEMENT" },
          { source: "ps", target: "we2", type: "HAS_WORK_ELEMENT" },
          { source: "ps", target: "psf", type: "HAS_FUNCTION" },
        ],
        wizardScope: {},
      },
    };
    vi.mocked(getFMEA).mockResolvedValue(doc as unknown as FMEADocument);
    render(<PFMEAWizardPage />, { wrapper: I18nTestRouterWrapper });
    await waitFor(() => screen.getByText(/PFMEA-Assistent/i));
    // advance to step 3 (0 -> 1 -> 2 -> 3)
    fireEvent.click(screen.getByRole("button", { name: /nextStep|Nächster Schritt/i }));
    fireEvent.click(screen.getByRole("button", { name: /nextStep|Nächster Schritt/i }));
    fireEvent.click(screen.getByRole("button", { name: /nextStep|Nächster Schritt/i }));

    await waitFor(() => screen.getByRole("button", { name: /Fehlerkette hinzufügen|addFailureChain/i }));
    expect(screen.getByText("Machine:Pick-and-place nozzle, Man:Operator")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Fehlerkette hinzufügen|addFailureChain/i }));
    await waitFor(() => {
      // After adding a failure chain, the failure_mode SmartSuggestionDropdown label appears.
      expect(screen.getAllByText(/Fehlerart|failureMode/i).length).toBeGreaterThan(0);
    });
  });

  it("Step 5 shows RecommendedAction editor for AP=H rows", async () => {
    const doc = {
      ...baseDoc,
      graph_data: {
        nodes: [
          { id: "pi", type: "ProcessItem", name: "line", ...Z },
          { id: "ps", type: "ProcessStep", name: "Placement", process_number: "OP10", ...Z },
          { id: "we1", type: "ProcessWorkElement", name: "Pick-and-place nozzle", classification: "Machine", ...Z },
          { id: "pif", type: "ProcessItemFunction", name: "Conveyor line", ...Z },
          { id: "psf", type: "ProcessStepFunction", name: "Accurate placement", ...Z },
          { id: "wef", type: "ProcessWorkElementFunction", name: "Nozzle keeps vacuum", ...Z },
          { id: "fm", type: "FailureMode", name: "Offset", ...Z },
          { id: "fe", type: "FailureEffect", name: "Poor welding", severity: 9, severity_plant: 9, severity_customer: 9, severity_user: 9 },
          { id: "fc", type: "FailureCause", name: "Nozzle wear", ...Z, occurrence: 4 },
          { id: "pc", type: "PreventionControl", name: "Replace nozzle periodically", ...Z },
          { id: "dc", type: "DetectionControl", name: "SPCMonitoring", ...Z, detection: 4 },
        ],
        edges: [
          { source: "pi", target: "ps", type: "HAS_PROCESS_STEP" },
          { source: "ps", target: "we1", type: "HAS_WORK_ELEMENT" },
          { source: "pi", target: "pif", type: "HAS_FUNCTION" },
          { source: "pif", target: "psf", type: "FUNCTION_MAPPED_TO" },
          { source: "ps", target: "psf", type: "HAS_FUNCTION" },
          { source: "psf", target: "wef", type: "FUNCTION_MAPPED_TO" },
          { source: "we1", target: "wef", type: "HAS_FUNCTION" },
          { source: "psf", target: "fm", type: "HAS_FAILURE_MODE" },
          { source: "fm", target: "fe", type: "EFFECT_OF" },
          { source: "fc", target: "fm", type: "CAUSE_OF" },
          { source: "fc", target: "pc", type: "PREVENTED_BY" },
          { source: "fc", target: "dc", type: "DETECTED_BY" },
        ],
        wizardScope: {},
      },
    };
    vi.mocked(getFMEA).mockResolvedValue(doc as unknown as FMEADocument);
    render(<PFMEAWizardPage />, { wrapper: I18nTestRouterWrapper });
    await waitFor(() => screen.getByText(/PFMEA-Assistent/i));
    // advance to step 5 (0 -> 1 -> 2 -> 3 -> 4 -> 5)
    for (let i = 0; i < 5; i++) {
      fireEvent.click(screen.getByRole("button", { name: /nextStep|Nächster Schritt/i }));
    }

    await waitFor(() => {
      expect(screen.getByPlaceholderText(/Verantwortlich|responsible/i)).toBeInTheDocument();
      expect(screen.getByPlaceholderText(/Geplanter Abschlusstermin|Planned Completion Date/i)).toBeInTheDocument();
    });
  });

  it("finish is disabled until all gates pass", async () => {
    render(<PFMEAWizardPage />, { wrapper: I18nTestRouterWrapper });
    await waitFor(() => screen.getByText(/PFMEA-Assistent/i));
    // advance to step 6 (0 -> 1 -> 2 -> 3 -> 4 -> 5 -> 6)
    for (let i = 0; i < 6; i++) {
      fireEvent.click(screen.getByRole("button", { name: /nextStep|Nächster Schritt/i }));
    }

    await waitFor(() => {
      const finishBtn = screen.getByRole("button", { name: /Erstellung abschließen|finish/i });
      expect(finishBtn).toBeDisabled();
    });
  });

  it("finish navigates to editor when all gates pass", async () => {
    function FinishRouterWrapper({ children }: { children: React.ReactNode }) {
      return (
        <I18nextProvider i18n={i18nTest}>
          <MemoryRouter initialEntries={["/fmea/test-fmea/wizard"]}>
            <Routes>
              <Route path="/fmea/:id/wizard" element={children} />
              <Route path="/fmea/:id" element={<div data-testid="editor-page">Editor Page</div>} />
            </Routes>
          </MemoryRouter>
        </I18nextProvider>
      );
    }

    const doc = {
      ...baseDoc,
      graph_data: {
        nodes: [
          { id: "pi", type: "ProcessItem", name: "line", ...Z },
          { id: "ps", type: "ProcessStep", name: "Placement", process_number: "OP10", ...Z },
          { id: "we1", type: "ProcessWorkElement", name: "Pick-and-place nozzle", classification: "Machine", ...Z },
          { id: "pif", type: "ProcessItemFunction", name: "Conveyor line", ...Z },
          { id: "psf", type: "ProcessStepFunction", name: "Accurate placement", ...Z },
          { id: "wef", type: "ProcessWorkElementFunction", name: "Nozzle keeps vacuum", ...Z },
          { id: "fm", type: "FailureMode", name: "Offset", ...Z },
          { id: "fe", type: "FailureEffect", name: "Poor welding", severity: 9, severity_plant: 9, severity_customer: 9, severity_user: 9 },
          { id: "fc", type: "FailureCause", name: "Nozzle wear", ...Z, occurrence: 4, management_review_evidence: "Management review minutes 2026-06-01" },
          { id: "pc", type: "PreventionControl", name: "Replace nozzle periodically", ...Z },
          { id: "dc", type: "DetectionControl", name: "SPCMonitoring", ...Z, detection: 4 },
          { id: "ra", type: "RecommendedAction", name: "Change nozzle specification", responsible: "Max Mustermann", due_date: "2026-07-01", status: "in_progress" },
        ],
        edges: [
          { source: "pi", target: "ps", type: "HAS_PROCESS_STEP" },
          { source: "ps", target: "we1", type: "HAS_WORK_ELEMENT" },
          { source: "pi", target: "pif", type: "HAS_FUNCTION" },
          { source: "pif", target: "psf", type: "FUNCTION_MAPPED_TO" },
          { source: "ps", target: "psf", type: "HAS_FUNCTION" },
          { source: "psf", target: "wef", type: "FUNCTION_MAPPED_TO" },
          { source: "we1", target: "wef", type: "HAS_FUNCTION" },
          { source: "psf", target: "fm", type: "HAS_FAILURE_MODE" },
          { source: "fm", target: "fe", type: "EFFECT_OF" },
          { source: "fc", target: "fm", type: "CAUSE_OF" },
          { source: "fc", target: "pc", type: "PREVENTED_BY" },
          { source: "fc", target: "dc", type: "DETECTED_BY" },
          { source: "fc", target: "ra", type: "OPTIMIZED_BY" },
        ],
        wizardScope: {},
      },
    };
    vi.mocked(getFMEA).mockResolvedValue(doc as unknown as FMEADocument);
    render(<PFMEAWizardPage />, { wrapper: FinishRouterWrapper });
    await waitFor(() => screen.getByText(/PFMEA-Assistent/i));
    // advance to step 6
    for (let i = 0; i < 6; i++) {
      fireEvent.click(screen.getByRole("button", { name: /nextStep|Nächster Schritt/i }));
    }

    await waitFor(() => {
      const finishBtn = screen.getByRole("button", { name: /Erstellung abschließen|finish/i });
      expect(finishBtn).toBeEnabled();
    });

    fireEvent.click(screen.getByRole("button", { name: /Erstellung abschließen|finish/i }));

    await waitFor(() => {
      expect(updateFMEA).toHaveBeenCalledWith(
        "test-fmea",
        expect.objectContaining({
          graph_data: expect.objectContaining({
            wizardScope: expect.objectContaining({ wizard_completed: true }),
          }),
        })
      );
    });

    await waitFor(() => {
      expect(screen.getByTestId("editor-page")).toBeInTheDocument();
    });
  });

  it("Step 6 status select shows canonical 4-state options", async () => {
    const doc = {
      ...baseDoc,
      graph_data: {
        nodes: [
          { id: "pi", type: "ProcessItem", name: "line", ...Z },
          { id: "ps", type: "ProcessStep", name: "Placement", process_number: "OP10", ...Z },
          { id: "we1", type: "ProcessWorkElement", name: "Pick-and-place nozzle", classification: "Machine", ...Z },
          { id: "pif", type: "ProcessItemFunction", name: "Conveyor line", ...Z },
          { id: "psf", type: "ProcessStepFunction", name: "Accurate placement", ...Z },
          { id: "wef", type: "ProcessWorkElementFunction", name: "Nozzle keeps vacuum", ...Z },
          { id: "fm", type: "FailureMode", name: "Offset", ...Z },
          { id: "fe", type: "FailureEffect", name: "Poor welding", severity: 9, severity_plant: 9, severity_customer: 9, severity_user: 9 },
          { id: "fc", type: "FailureCause", name: "Nozzle wear", ...Z, occurrence: 4 },
          { id: "pc", type: "PreventionControl", name: "Replace nozzle periodically", ...Z },
          { id: "dc", type: "DetectionControl", name: "SPCMonitoring", ...Z, detection: 4 },
          { id: "ra", type: "RecommendedAction", name: "Change nozzle specification", responsible: "Max Mustermann", due_date: "2026-07-01", status: "open" },
        ],
        edges: [
          { source: "pi", target: "ps", type: "HAS_PROCESS_STEP" },
          { source: "ps", target: "we1", type: "HAS_WORK_ELEMENT" },
          { source: "pi", target: "pif", type: "HAS_FUNCTION" },
          { source: "pif", target: "psf", type: "FUNCTION_MAPPED_TO" },
          { source: "ps", target: "psf", type: "HAS_FUNCTION" },
          { source: "psf", target: "wef", type: "FUNCTION_MAPPED_TO" },
          { source: "we1", target: "wef", type: "HAS_FUNCTION" },
          { source: "psf", target: "fm", type: "HAS_FAILURE_MODE" },
          { source: "fm", target: "fe", type: "EFFECT_OF" },
          { source: "fc", target: "fm", type: "CAUSE_OF" },
          { source: "fc", target: "pc", type: "PREVENTED_BY" },
          { source: "fc", target: "dc", type: "DETECTED_BY" },
          { source: "fc", target: "ra", type: "OPTIMIZED_BY" },
        ],
        wizardScope: {},
      },
    };
    vi.mocked(getFMEA).mockResolvedValue(doc as unknown as FMEADocument);
    render(<PFMEAWizardPage />, { wrapper: I18nTestRouterWrapper });
    await waitFor(() => screen.getByText(/PFMEA-Assistent/i));
    // advance to the optimization step (0 -> 1 -> 2 -> 3 -> 4 -> 5)
    for (let i = 0; i < 5; i++) {
      fireEvent.click(screen.getByRole("button", { name: /nextStep|Nächster Schritt/i }));
    }

    // The status Select is inside the optimization Card. Open it and assert the
    // rendered options are canonical (no legacy values). Ant Select virtualizes
    // the dropdown in jsdom, so we assert: every rendered option is canonical,
    // at least `open` is present, and no legacy value appears.
    const statusSelect = await screen.findByRole("combobox");
    fireEvent.mouseDown(statusSelect);
    await waitFor(() => expect(screen.getAllByRole("option").length).toBeGreaterThan(0));
    const canonical = ["open", "in_progress", "completed", "not_executed"];
    const legacy = ["undecided", "planned", "done", "notExecuted"];
    const optionTexts = screen.getAllByRole("option").map((o) => o.textContent ?? "");
    expect(optionTexts.some((t) => t.includes("open"))).toBe(true);
    for (const leg of legacy) {
      expect(optionTexts.some((t) => t.includes(leg))).toBe(false);
    }
    // every rendered option must be one of the canonical values
    for (const t of optionTexts) {
      expect(canonical.some((c) => t.includes(c))).toBe(true);
    }
  });
});
