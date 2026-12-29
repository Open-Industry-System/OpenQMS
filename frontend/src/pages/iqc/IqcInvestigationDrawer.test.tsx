import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { App } from "antd";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { confirmInvestigation, prepareInvestigation, type InvestigationPreview } from "../../api/iqcInvestigations";
import IqcInvestigationDrawer from "./IqcInvestigationDrawer";

vi.mock("../../api/iqcInvestigations", () => ({ prepareInvestigation: vi.fn(), confirmInvestigation: vi.fn() }));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

const preview: InvestigationPreview = {
  version: "a".repeat(64),
  facts: { part: "Seal", lot: "L1", inspection_date: null, observation: "Black spot", concession_recorded: false },
  records: [], investigations: [], gaps: [], d2_draft: "Draft for review", next_step: "check_existing",
};

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

const view = (id: string) => <MemoryRouter><App><IqcInvestigationDrawer id={id} /></App></MemoryRouter>;

it("verifies the displayed version before copying and removes a rejected draft", async () => {
  vi.mocked(prepareInvestigation).mockResolvedValue(preview);
  vi.mocked(confirmInvestigation).mockRejectedValue({ response: { status: 409 } });
  render(view("inspection"));

  fireEvent.click(screen.getByRole("button", { name: "investigation.prepare" }));
  expect(await screen.findByRole("textbox", { name: "investigation.draft" })).toHaveValue("Draft for review");
  expect(confirmInvestigation).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "investigation.confirm" }));
  await waitFor(() => expect(screen.getByText("investigation.unavailable")).toBeVisible());
  expect(confirmInvestigation).toHaveBeenCalledWith("inspection", preview.version, expect.any(AbortSignal));
  expect(screen.queryByRole("textbox", { name: "investigation.draft" })).not.toBeInTheDocument();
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
