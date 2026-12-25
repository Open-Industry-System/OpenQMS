import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { App } from "antd";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { expect, it, vi } from "vitest";
import ComplaintDetailPage from "./ComplaintDetailPage";

const { actor, createCAPAFromComplaint } = vi.hoisted(() => ({
  actor: { user: { permissions: { customer_quality: 3, capa: 2 } } },
  createCAPAFromComplaint: vi.fn(),
}));

vi.mock("../../store/authStore", () => ({
  useAuthStore: (select: (value: typeof actor) => unknown) => select(actor),
}));
vi.mock("../../api/customerQuality", () => ({
  getComplaint: vi.fn().mockResolvedValue({ complaint_no: "CQ-16", status: "open", reopenings: [] }),
  createCAPAFromComplaint,
}));
vi.mock("./ComplaintEvidencePanel", () => ({ default: () => null }));
vi.mock("./ComplaintImpactPanel", () => ({ default: () => null }));
vi.mock("./ComplaintSchedulePanel", () => ({ default: () => null }));

it("discards an unsent 8D number when CAPA creation is revoked", async () => {
  const page = () => (
    <App>
      <MemoryRouter initialEntries={["/complaints/c1"]}>
        <Routes><Route path="/complaints/:id" element={<ComplaintDetailPage />} /></Routes>
      </MemoryRouter>
    </App>
  );
  const { rerender } = render(page());
  await screen.findByText("CQ-16");
  expect(screen.getByLabelText("Related CAPA ID")).toBeVisible();
  expect(screen.queryByLabelText("Related FMEA ID")).not.toBeInTheDocument();
  const input = screen.getByLabelText("New 8D No.");
  fireEvent.change(input, { target: { value: "8D-42" } });
  actor.user = { permissions: { customer_quality: 3, capa: 1 } };
  rerender(page());
  expect(screen.queryByLabelText("New 8D No.")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Update Links" }));
  await waitFor(() => expect(screen.getByText("Links updated")).toBeVisible());
  expect(createCAPAFromComplaint).not.toHaveBeenCalled();
  actor.user = { permissions: { customer_quality: 3, capa: 2 } };
  rerender(page());
  expect(screen.getByLabelText("New 8D No.")).toHaveValue("");
  actor.user = { permissions: { customer_quality: 3, capa: 0 } };
  rerender(page());
  expect(screen.queryByLabelText("Related CAPA ID")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Update Links" })).not.toBeInTheDocument();
});
