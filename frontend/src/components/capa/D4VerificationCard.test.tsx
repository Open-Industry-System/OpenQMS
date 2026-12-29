import { describe, it, expect, vi, beforeEach, afterAll } from "vitest";
import { render, screen, fireEvent, waitFor, configure, act } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
configure({ testIdAttribute: "data-e2e" });
afterAll(() => configure({ testIdAttribute: "data-testid" }));
import { App, ConfigProvider } from "antd";
import { MemoryRouter } from "react-router-dom";
import type { Verification } from "../../types";
import D4VerificationCard from "./D4VerificationCard";

vi.mock("../../api/capa", () => ({
  listVerifications: vi.fn(),
  createVerification: vi.fn(),
  updateVerification: vi.fn(),
}));

import { listVerifications, createVerification, updateVerification } from "../../api/capa";

const renderCard = (props = {}) => render(
  <MemoryRouter>
    <ConfigProvider><App><D4VerificationCard capaId="c1" canEdit={true} currentRootCause="rc" fmeaRefId={null} {...props} /></App></ConfigProvider>
  </MemoryRouter>
);

beforeEach(() => vi.clearAllMocks());

describe("D4VerificationCard", () => {
  it("creates verification via POST with conclusion=passed + full payload", async () => {
    const user = userEvent.setup();
    (listVerifications as any).mockResolvedValue([]);
    (createVerification as any).mockResolvedValue({ verification_id: "v2", conclusion: "passed" });
    renderCard();
    fireEvent.click(screen.getByTestId("d4-verification-new"));
    expect(screen.queryByTestId("verification-root-cause")).toBeNull();
    expect(screen.getByTestId("verification-current-root")).toHaveTextContent("rc");
    expect(createVerification).not.toHaveBeenCalled();
    const methodSelect = screen.getByTestId("verification-method").querySelector(".ant-select-selector")!;
    await user.click(methodSelect);
    await waitFor(() => expect(screen.getByText("Measurement")).toBeInTheDocument());
    await user.click(screen.getByText("Measurement"));
    fireEvent.change(screen.getByTestId("verification-result").querySelector("textarea")!, { target: { value: "ok" } });
    fireEvent.click(screen.getByTestId("verify-pass"));
    await waitFor(() => expect(createVerification).toHaveBeenCalledWith("c1", {
      root_cause_text: "rc",
      method: "measurement",
      result: "ok",
      conclusion: "passed",
      evidence_attachments: [],
      source_ref: null,
    }, expect.any(AbortSignal)));
  });

  it("patches existing record conclusion=failed via list inline button (PATCH not re-POST)", async () => {
    (listVerifications as any).mockResolvedValue([
      { verification_id: "v1", capa_id: "c1", root_cause_text: "rc", method: "measurement",
        result: "r", conclusion: "pending", evidence_attachments: [], source_ref: null,
        verified_by: null, verified_at: null, created_at: "2026-07-03" },
    ]);
    (updateVerification as any).mockResolvedValue({ verification_id: "v1", conclusion: "failed" });
    renderCard();
    await waitFor(() => expect(screen.queryByTestId("verification-item-0")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("verify-fail-0"));
    await waitFor(() => expect(updateVerification).toHaveBeenCalledWith("c1", "v1", { conclusion: "failed" }, expect.any(AbortSignal)));
    expect(createVerification).not.toHaveBeenCalled();
  });

  it("patches existing draft->passed via list inline button", async () => {
    (listVerifications as any).mockResolvedValue([
      { verification_id: "v1", capa_id: "c1", root_cause_text: "rc", method: "observation",
        result: "r", conclusion: "pending", evidence_attachments: [{ filename: "a.jpg", size: 1 }], source_ref: null,
        verified_by: null, verified_at: null, created_at: "2026-07-03" },
    ]);
    (updateVerification as any).mockResolvedValue({ verification_id: "v1", conclusion: "passed" });
    renderCard();
    await waitFor(() => expect(screen.queryByTestId("verification-item-0")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("verify-pass-0"));
    await waitFor(() => expect(updateVerification).toHaveBeenCalledWith("c1", "v1", { conclusion: "passed" }, expect.any(AbortSignal)));
  });

  it.each(["pass", "fail"])("requires method and nonblank result for %s, even with evidence", async decision => {
    vi.mocked(listVerifications).mockResolvedValue([]);
    const user = userEvent.setup();
    renderCard();
    fireEvent.click(screen.getByTestId("d4-verification-new"));
    fireEvent.change(screen.getByTestId("verification-reference").querySelector("input")!, { target: { value: "M1" } });
    const result = screen.getByTestId("verification-result").querySelector("textarea")!;
    fireEvent.change(result, { target: { value: "Measured" } });
    fireEvent.click(screen.getByTestId(`verify-${decision}`));
    await waitFor(() => expect(screen.getByTestId("verification-method").querySelector("input")).toHaveAttribute("aria-invalid", "true"));
    expect(createVerification).not.toHaveBeenCalled();
    await user.click(screen.getByTestId("verification-method").querySelector(".ant-select-selector")!);
    await user.click(await screen.findByText("Measurement"));
    fireEvent.change(result, { target: { value: "   " } });
    fireEvent.click(screen.getByTestId(`verify-${decision}`));
    expect(await screen.findByText("Enter the verification result")).toBeInTheDocument();
    expect(createVerification).not.toHaveBeenCalled();
  });

  it("uses the D2 process and requires a reference and cause type to pass", async () => {
    const user = userEvent.setup();
    vi.mocked(listVerifications).mockResolvedValue([]);
    renderCard({ processStep: "OP20" });
    fireEvent.click(screen.getByTestId("d4-verification-new"));
    expect(screen.getByDisplayValue("OP20")).toHaveAttribute("readonly");
    expect(screen.getAllByText("Required to pass")).toHaveLength(2);
    await user.click(screen.getByTestId("verification-method").querySelector(".ant-select-selector")!);
    await user.click(await screen.findByText("Observation"));
    fireEvent.change(screen.getByTestId("verification-result").querySelector("textarea")!, { target: { value: "Observed" } });
    fireEvent.click(screen.getByTestId("verify-pass"));
    expect(await screen.findByText("Select occurrence or escape")).toBeInTheDocument();
    expect(await screen.findByText("Enter the original evidence ID or link for this operation")).toBeInTheDocument();
    expect(createVerification).not.toHaveBeenCalled();
    await user.click(screen.getByTestId("verification-cause-type").querySelector(".ant-select-selector")!);
    await user.click(await screen.findByText("Occurrence"));
    fireEvent.change(screen.getByTestId("verification-reference").querySelector("input")!, { target: { value: " M1 " } });
    fireEvent.click(screen.getByTestId("verify-pass"));
    expect(createVerification).toHaveBeenCalledWith("c1", expect.objectContaining({
      conclusion: "passed", evidence_attachments: [{ process_step: "OP20", cause_type: "occurrence", reference: "M1" }],
    }), expect.any(AbortSignal));
  });

  it("allows a failed investigation without D2 proof but never drops a selected type silently", async () => {
    const user = userEvent.setup();
    vi.mocked(listVerifications).mockResolvedValue([]);
    renderCard({ processStep: "OP20" });
    fireEvent.click(screen.getByTestId("d4-verification-new"));
    await user.click(screen.getByTestId("verification-method").querySelector(".ant-select-selector")!);
    await user.click(await screen.findByText("Observation"));
    fireEvent.change(screen.getByTestId("verification-result").querySelector("textarea")!, { target: { value: "No match" } });
    await user.click(screen.getByTestId("verification-cause-type").querySelector(".ant-select-selector")!);
    await user.click(await screen.findByText("Escape"));
    fireEvent.click(screen.getByTestId("verify-fail"));
    expect(await screen.findByText(/or clear the type/)).toBeInTheDocument();
    expect(createVerification).not.toHaveBeenCalled();
    fireEvent.mouseDown(screen.getByTestId("verification-cause-type").querySelector(".ant-select-clear")!);
    fireEvent.click(screen.getByTestId("verify-fail"));
    expect(createVerification).toHaveBeenCalledWith("c1", expect.objectContaining({
      conclusion: "failed", evidence_attachments: [],
    }), expect.any(AbortSignal));
  });

  it("completes the original draft without changing its target, source or past evidence", async () => {
    const user = userEvent.setup();
    const prior = { filename: "m.jpg", size: 31 };
    vi.mocked(listVerifications).mockResolvedValue([{
      verification_id: "v1", capa_id: "c1", root_cause_text: "independent", method: null, result: null,
      conclusion: "pending", is_verified: false, evidence_attachments: [prior],
      source_ref: { fmea_id: "f1", cause_node_id: "n1" }, verified_by: null, verified_at: null, created_at: "2026-07-03",
    }]);
    renderCard();
    fireEvent.click(await screen.findByTestId("verification-complete-0"));
    expect(screen.getByTestId("verification-current-root")).toHaveTextContent("independent");
    expect(screen.queryByTestId("d4-cause-select")).toBeNull();
    fireEvent.click(screen.getByTestId("verify-fail"));
    expect(updateVerification).not.toHaveBeenCalled();
    await user.click(screen.getByTestId("verification-method").querySelector(".ant-select-selector")!);
    await user.click(await screen.findByText("Reproduction"));
    fireEvent.change(screen.getByTestId("verification-result").querySelector("textarea")!, { target: { value: "Not reproduced" } });
    fireEvent.change(screen.getByTestId("verification-reference").querySelector("input")!, { target: { value: "R2" } });
    fireEvent.click(screen.getByTestId("verify-fail"));
    expect(updateVerification).toHaveBeenCalledWith("c1", "v1", {
      method: "reproduction", result: "Not reproduced", conclusion: "failed",
      evidence_attachments: [prior, { reference: "R2" }],
    }, expect.any(AbortSignal));
    expect(createVerification).not.toHaveBeenCalled();
  });

  it("renders conclusion three-state tag (draft/passed/failed), not 2-state is_verified", async () => {
    (listVerifications as any).mockResolvedValue([
      { verification_id: "v1", capa_id: "c1", root_cause_text: "rc1", method: "measurement",
        result: "r", conclusion: "pending", evidence_attachments: [], source_ref: null,
        verified_by: null, verified_at: null, created_at: "2026-07-03" },
      { verification_id: "v2", capa_id: "c1", root_cause_text: "rc2", method: "observation",
        result: "r", conclusion: "passed", evidence_attachments: [], source_ref: null,
        verified_by: "u", verified_at: "2026-07-03", created_at: "2026-07-03" },
      { verification_id: "v3", capa_id: "c1", root_cause_text: "rc3", method: "reproduction",
        result: "r", conclusion: "failed", evidence_attachments: [], source_ref: null,
        verified_by: null, verified_at: null, created_at: "2026-07-03" },
    ]);
    renderCard();
    await waitFor(() => expect(screen.queryByTestId("verification-conclusion-0")).toBeInTheDocument());
    expect(screen.getByTestId("verification-conclusion-0").textContent).toContain("⏳");
    expect(screen.getByTestId("verification-conclusion-1").textContent).toContain("✅");
    expect(screen.getByTestId("verification-conclusion-2").textContent).toContain("❌");
    expect(screen.queryByTestId("verification-is-verified")).not.toBeInTheDocument();
  });

  it("save-draft creates pending record without detail validation", async () => {
    (listVerifications as any).mockResolvedValue([]);
    (createVerification as any).mockResolvedValue({ verification_id: "v2", conclusion: "pending" });
    renderCard();
    fireEvent.click(screen.getByTestId("d4-verification-new"));
    fireEvent.click(screen.getByTestId("verification-other-root"));
    fireEvent.change(screen.getByTestId("verification-root-cause").querySelector("textarea")!, { target: { value: "rc1" } });
    fireEvent.click(screen.getByTestId("verify-save-draft"));
    await waitFor(() => expect(createVerification).toHaveBeenCalledWith("c1", {
      root_cause_text: "rc1",
      method: undefined,
      result: undefined,
      conclusion: "pending",
      evidence_attachments: [],
      source_ref: null,
    }, expect.any(AbortSignal)));
  });

  it("blocks verification until the official text is saved", async () => {
    vi.mocked(listVerifications).mockResolvedValue([]);
    renderCard({ rootPending: true });
    expect(await screen.findByTestId("d4-verification-new")).toBeDisabled();
  });

  it("requires a nonblank independent cause when D4 has no official text", async () => {
    vi.mocked(listVerifications).mockResolvedValue([]);
    renderCard({ currentRootCause: null });
    fireEvent.click(screen.getByTestId("d4-verification-new"));
    expect(screen.queryByTestId("verification-other-root")).toBeNull();
    const field = screen.getByTestId("verification-root-cause").querySelector("textarea")!;
    fireEvent.change(field, { target: { value: "  " } });
    fireEvent.click(screen.getByTestId("verify-save-draft"));
    expect(createVerification).not.toHaveBeenCalled();
    fireEvent.change(field, { target: { value: "independent" } });
    fireEvent.click(screen.getByTestId("verify-save-draft"));
    await waitFor(() => expect(createVerification).toHaveBeenCalledWith("c1",
      expect.objectContaining({ root_cause_text: "independent", conclusion: "pending" }), expect.any(AbortSignal)));
  });

  it("renders method Select with three options", async () => {
    const user = userEvent.setup();
    (listVerifications as any).mockResolvedValue([]);
    renderCard();
    fireEvent.click(screen.getByTestId("d4-verification-new"));
    const methodSelect = screen.getByTestId("verification-method").querySelector(".ant-select-selector")!;
    await user.click(methodSelect);
    await waitFor(() => {
      expect(screen.getByText("Measurement")).toBeInTheDocument();
      expect(screen.getByText("Observation")).toBeInTheDocument();
      expect(screen.getByText("Reproduction")).toBeInTheDocument();
    });
  });
});

it('retains readonly known source restrictions when current reference is cleared',async()=>{
 (listVerifications as any).mockResolvedValue([{verification_id:'v1',capa_id:'c1',root_cause_text:'rc',method:null,result:null,conclusion:'pending',is_verified:false,evidence_attachments:[],source_ref:null,known_source_origins:[{kind:'fmea',fmea_id:'historical-fmea',cause_node_id:'historical-cause',factory_id:'factory',product_line_code:'line'}],verified_by:null,verified_at:null,created_at:'2026-11-16'}]);
 renderCard({currentRootCause:null,fmeaRefId:null,canEdit:false});
 expect(await screen.findByText(/historical-fmea/)).toBeInTheDocument();
 expect(screen.getByText(/清空或替换当前引用不解除已知来源限制/)).toBeInTheDocument();
});

it("preserves a draft during refresh and discards it after access is denied", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  try {
    vi.mocked(listVerifications)
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce([])
      .mockRejectedValueOnce({ response: { status: 403 } })
      .mockResolvedValueOnce([]);
    await act(async () => { renderCard(); });
    const open = () => fireEvent.click(screen.getByTestId("d4-verification-new"));
    const result = () => screen.getByTestId("verification-result").querySelector("textarea")!;
    const tick = () => act(async () => { vi.advanceTimersByTime(2000); });
    open();
    expect(screen.getByTestId("verification-current-root")).toHaveTextContent("rc");
    fireEvent.change(result(), { target: { value: "unfinished evidence" } });
    await tick();
    expect(result()).toHaveValue("unfinished evidence");
    await tick();
    expect(screen.queryByTestId("verification-result")).toBeNull();
    await tick();
    open();
    expect(result()).toHaveValue("");
    expect(screen.getByTestId("verification-current-root")).toHaveTextContent("rc");
  } finally {
    vi.useRealTimers();
  }
});

it("keeps empty and populated views mounted during polls, then clears evidence on denial", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  try {
    let publish!: (rows: Verification[]) => void;
    let deny!: (reason: unknown) => void;
    vi.mocked(listVerifications)
      .mockResolvedValueOnce([])
      .mockReturnValueOnce(new Promise(resolve => { publish = resolve; }))
      .mockReturnValueOnce(new Promise((_, reject) => { deny = reject; }));

    await act(async () => { renderCard({ canEdit: false }); });
    const empty = screen.getByText("No verification records");
    act(() => { vi.advanceTimersByTime(2000); });
    expect(listVerifications).toHaveBeenCalledTimes(2);
    expect(empty).toBeInTheDocument();

    await act(async () => publish([{
      verification_id: "v1", capa_id: "c1", root_cause_text: "protected-verification",
      method: null, result: null, conclusion: "pending", is_verified: false,
      evidence_attachments: [], source_ref: null, verified_by: null, verified_at: null,
      created_at: "2026-11-16",
    }]));
    const evidence = screen.getByText("protected-verification");
    act(() => { vi.advanceTimersByTime(2000); });
    expect(listVerifications).toHaveBeenCalledTimes(3);
    expect(evidence).toBeInTheDocument();

    await act(async () => deny({ response: { status: 403 } }));
    expect(screen.queryByText("protected-verification")).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

it('does not restore an older authorized verification body after a newer poll returns 403',async()=>{
 let resolve!:(v:any)=>void;
 (listVerifications as any).mockReturnValueOnce(new Promise(r=>resolve=r)).mockRejectedValue({response:{status:403}});
 renderCard({canEdit:false});
 await waitFor(()=>expect(listVerifications).toHaveBeenCalledTimes(2),{timeout:3000});
 await act(async()=>resolve([{verification_id:'old-v',capa_id:'c1',root_cause_text:'revoked-old-root',method:null,result:null,conclusion:'pending',is_verified:false,evidence_attachments:[],source_ref:null,known_source_origins:[{kind:'fmea',fmea_id:'revoked-fmea',cause_node_id:'revoked-cause',factory_id:'factory',product_line_code:'line'}],verified_by:null,verified_at:null,created_at:'2026-11-16'}]));
 expect(screen.queryByText('revoked-old-root')).toBeNull();
 expect(screen.queryByText(/revoked-fmea/)).toBeNull();
});

it.each([
  [null, /before proceeding to D5/],
  [{ fmea_id: "f1", cause_node_id: "cause" }, /If the source is unconfirmed/],
] as const)("guides the employee before D5 without declaring coverage (%j)", async (source, message) => {
  vi.mocked(listVerifications).mockResolvedValue([{
    verification_id: "v1", root_cause_text: "rc", conclusion: "passed",
    capa_id: "c1", method: "measurement", result: "ok", is_verified: true, evidence_attachments: [],
    verified_by: null, verified_at: null, created_at: "2026-07-03",
    source_ref: source,
  }]);
  renderCard({ canDeclareSource: true });
  expect(await screen.findByText(message)).toBeVisible();
  expect(updateVerification).not.toHaveBeenCalled();
});
