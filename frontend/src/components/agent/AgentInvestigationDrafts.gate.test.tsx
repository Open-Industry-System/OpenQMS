import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import * as api from "../../api/agentTasks";
import type { AgentTask, RuntimeResult } from "../../types/agentTask";
import AgentInvestigationDrafts from "./AgentInvestigationDrafts";

vi.mock("../../api/agentTasks", () => ({
  listInvestigations: vi.fn(), prepareInvestigation: vi.fn(), decideInvestigation: vi.fn(),
}));
vi.mock("./useAgentTaskActivity", () => ({
  readAgentIdentity: () => "owner", readAgentCredential: () => "credential",
}));

const task: AgentTask = {
  task_id: "task", target_capa_id: "report", factory_id: "factory", approval_mode: "manual",
  preferred_installation_id: "plugin", status: "completed", created_at: "", updated_at: "",
};
const result: RuntimeResult = {
  result_id: "result", task_id: task.task_id, run_id: "run", data_class: "restricted",
  sources: [{ projection_id: "capa.d4.summary.masked.v1", projection_digest: "digest",
    receipt_id: "receipt", data_class: "internal", source_capa_id: "report" }],
  payload: { support: ["抽检数据"], opposition: [], explanations: [], conditional_recommendations: [],
    missing_information: ["复核测量记录"] },
};
const pending: api.Investigation = {
  draft_id: "draft", task_id: "task", result_id: "result", approval_mode: "manual", status: "pending",
  review: "manual", created_at: "2026-12-30T09:00:00Z", source_digest: "digest",
  document_no: "8D-0042", evidence: result.payload.support, opposition: [], follow_up: result.payload.missing_information,
  receipts: ["receipt"], references: ["8D-0042 · D4"],
};
const page = { items: [pending], total: 1, page: 1, page_size: 5 };

function open() {
  render(<MemoryRouter><AgentInvestigationDrafts task={task} result={result} mode="full"
    identity="owner" credential="credential" disabled={false} reloadMode={() => {}} /></MemoryRouter>);
  fireEvent.click(screen.getByRole("button", { name: "调查材料草稿" }));
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.listInvestigations).mockResolvedValue(page);
});
afterEach(() => { cleanup(); vi.useRealTimers(); });

it("keeps the pending request on its original route and clears revoked material on refresh", async () => {
  vi.useFakeTimers();
  vi.mocked(api.listInvestigations).mockResolvedValueOnce(page).mockRejectedValue({ response: { status: 403 } });
  open();
  await act(async () => {});
  expect(screen.getByText("待人工批准 · 人工批准")).toBeVisible();
  expect(screen.getByText("复核测量记录")).toBeVisible();
  expect(api.prepareInvestigation).not.toHaveBeenCalled();
  await act(async () => vi.advanceTimersByTimeAsync(5000));
  expect(screen.queryByText("复核测量记录")).toBeNull();
  expect(screen.queryByText("批准保存材料")).toBeNull();
  expect(screen.getByRole("alert")).toBeVisible();
});

it("reuses the same request after a lost response without resubmitting text or authority", async () => {
  vi.mocked(api.prepareInvestigation).mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValueOnce({ ...pending, approval_mode: "full", status: "saved", review: "direct" });
  open();
  const send = await screen.findByRole("button", { name: "授权并保存调查材料" });
  fireEvent.click(send);
  await screen.findByText("未确认操作结果，请检查记录后重试。");
  fireEvent.click(send);
  await waitFor(() => expect(api.prepareInvestigation).toHaveBeenCalledTimes(2));
  const [first, second] = vi.mocked(api.prepareInvestigation).mock.calls;
  expect(first[1]).toEqual({ result_id: "result", expected_mode: "full", idempotency_key: expect.any(String) });
  expect(second[1]).toEqual(first[1]);
  expect(api.decideInvestigation).not.toHaveBeenCalled();
});
