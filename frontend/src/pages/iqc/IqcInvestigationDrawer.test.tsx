import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { App } from "antd";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { confirmInvestigation, handoffInvestigation, prepareInvestigation, type InvestigationPreview } from "../../api/iqcInvestigations";
import IqcInvestigationDrawer from "./IqcInvestigationDrawer";

vi.mock("../../api/iqcInvestigations", () => ({
  prepareInvestigation: vi.fn(), confirmInvestigation: vi.fn(), handoffInvestigation: vi.fn(),
}));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

const preview: InvestigationPreview = {
  version: "a".repeat(64),
  can_handoff: false,
  facts: { part: "Seal", lot: "L1", inspection_date: null, observation: "Black spot", concession_recorded: false },
  records: [], investigations: [], gaps: [], d2_draft: "Draft for review", next_step: "check_existing",
};

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

const view = (id: string, allowHandoff = true) => <MemoryRouter><App><Routes>
  <Route path="/" element={<IqcInvestigationDrawer id={id} allowHandoff={allowHandoff} />} />
  <Route path="/capa/linked" element={<div>Linked 8D</div>} />
</Routes></App></MemoryRouter>;

it("verifies the displayed version before copying and removes a rejected draft", async () => {
  vi.mocked(prepareInvestigation).mockResolvedValue(preview);
  vi.mocked(confirmInvestigation).mockRejectedValue({ response: { status: 409 } });
  render(view("inspection"));

  fireEvent.click(screen.getByRole("button", { name: "investigation.prepare" }));
  expect(await screen.findByRole("textbox", { name: "investigation.draft" })).toHaveValue("Draft for review");
  expect(confirmInvestigation).not.toHaveBeenCalled();
  expect(screen.queryByRole("button", { name: "investigation.handoff" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "investigation.confirm" }));
  await waitFor(() => expect(screen.getByText("investigation.unavailable")).toBeVisible());
  expect(confirmInvestigation).toHaveBeenCalledWith("inspection", preview.version, expect.any(AbortSignal));
  expect(screen.queryByRole("textbox", { name: "investigation.draft" })).not.toBeInTheDocument();
});

it("requires a reason and sends only the reviewed version and lot before opening the linked report", async () => {
  vi.mocked(prepareInvestigation).mockResolvedValue({ ...preview, can_handoff: true });
  vi.mocked(handoffInvestigation).mockResolvedValue("linked");
  render(view("inspection"));
  fireEvent.click(screen.getByRole("button", { name: "investigation.prepare" }));
  const submit = await screen.findByRole("button", { name: "investigation.handoff" });
  expect(submit).toBeDisabled();
  fireEvent.change(screen.getByLabelText("investigation.reason"), { target: { value: " Investigate leakage " } });
  expect(handoffInvestigation).not.toHaveBeenCalled();
  fireEvent.click(submit);
  expect(await screen.findByText("Linked 8D")).toBeVisible();
  expect(handoffInvestigation).toHaveBeenCalledWith("inspection", {
    version: preview.version, lot_no: "L1", reason: "Investigate leakage",
  }, expect.any(AbortSignal));
  expect(confirmInvestigation).not.toHaveBeenCalled();
});

it("removes evidence and the handoff action on loss of authority", async () => {
  vi.mocked(prepareInvestigation).mockResolvedValue({ ...preview, can_handoff: true });
  vi.mocked(handoffInvestigation).mockRejectedValue({ response: { status: 404 } });
  const panel = render(view("inspection"));
  fireEvent.click(screen.getByRole("button", { name: "investigation.prepare" }));
  fireEvent.change(await screen.findByLabelText("investigation.reason"), { target: { value: "Check" } });
  fireEvent.click(screen.getByRole("button", { name: "investigation.handoff" }));
  expect(await screen.findByText("investigation.unavailable")).toBeVisible();
  expect(screen.queryByDisplayValue("Draft for review")).not.toBeInTheDocument();
  panel.rerender(view("inspection", false));
  fireEvent.click(screen.getByRole("button", { name: "investigation.prepare" }));
  expect(await screen.findByDisplayValue("Draft for review")).toBeVisible();
  expect(screen.queryByRole("button", { name: "investigation.handoff" })).not.toBeInTheDocument();
});

it("does not restore a late response after changing inspection", async () => {
  let finish!: (value: InvestigationPreview) => void;
  vi.mocked(prepareInvestigation).mockReturnValue(new Promise(resolve => { finish = resolve; }));
  const panel = render(view("first"));
  fireEvent.click(screen.getByRole("button", { name: "investigation.prepare" }));
  const [, signal] = vi.mocked(prepareInvestigation).mock.calls[0];
  panel.rerender(view("second"));
  expect(signal.aborted).toBe(true);
  await act(async () => finish(preview));
  expect(screen.queryByRole("textbox", { name: "investigation.draft" })).not.toBeInTheDocument();
});
