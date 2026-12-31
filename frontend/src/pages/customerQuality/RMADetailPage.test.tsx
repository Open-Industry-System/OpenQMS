import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { App } from "antd";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { expect, it, vi } from "vitest";
import RMADetailPage from "./RMADetailPage";

const { actor, getRMARecord, linkRMAComplaint } = vi.hoisted(() => ({
  actor: { user: { permissions: { customer_quality: 3 } } },
  getRMARecord: vi.fn(),
  linkRMAComplaint: vi.fn(),
}));

vi.mock("../../store/authStore", () => ({
  useAuthStore: (select: (value: typeof actor) => unknown) => select(actor),
}));
vi.mock("../../api/customerQuality", () => ({ getRMARecord, linkRMAComplaint }));
vi.mock("./RMAReceiptPanel", () => ({ default: () => null }));
vi.mock("./RMAWorkflowPanel", () => ({ default: () => null }));
vi.mock("./CloseoutDownloadButton", () => ({ default: () => null }));

it.each([
  ["closed", 4, false],
  ["cancelled", 4, false],
  ["open", 2, false],
  ["open", 3, true],
] as const)("checks complaint linking in %s at permission %i", async (status, permission, editable) => {
  actor.user = { permissions: { customer_quality: permission } };
  linkRMAComplaint.mockClear();
  getRMARecord.mockResolvedValue({
    rma_id: "r1", rma_no: "RMA-15", status, complaint_id: "c1", receipts: [],
    analysis_records: [], responsibility_decisions: [], dispositions: [],
  });
  render(
    <App>
      <MemoryRouter initialEntries={["/rma/r1"]}>
        <Routes><Route path="/rma/:id" element={<RMADetailPage />} /></Routes>
      </MemoryRouter>
    </App>,
  );
  await screen.findByText("RMA-15");
  const input = screen.getByLabelText("Related Complaint ID");
  expect(input).toHaveValue("c1");
  if (editable) {
    fireEvent.change(input, { target: { value: "c2" } });
    fireEvent.click(screen.getByRole("button", { name: "Update Links" }));
    await waitFor(() => expect(linkRMAComplaint).toHaveBeenCalledWith("r1", "c2"));
  } else {
    expect(input).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Update Links" })).not.toBeInTheDocument();
    expect(linkRMAComplaint).not.toHaveBeenCalled();
  }
});
