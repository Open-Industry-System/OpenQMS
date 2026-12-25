import { App } from "antd";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { expect, it, vi } from "vitest";
import InternalAuditDetailPage from "./InternalAuditDetailPage";

const chart = vi.hoisted(() => ({ setOption: vi.fn(), dispose: vi.fn() }));
vi.mock("../../config/echarts", () => ({ init: () => chart }));
vi.mock("../../api/audit", () => ({
  getAuditPlan: async () => ({
    audit_id: "example", status: "in_progress", checklist: [], team_members: [],
  }),
  listInternalAuditReports: async () => [],
  listInternalAuditParticipants: async () => [],
  listAuditFindings: async () => ({
    items: [{ finding_id: "one", finding_type: "major_nc", status: "open", description: "Fixture finding" }],
  }),
}));

it("draws findings loaded before the report tab opens and disposes the chart on exit", async () => {
  const { unmount } = render(
    <App>
      <MemoryRouter initialEntries={["/internal-audits/example"]}>
        <Routes>
          <Route path="/internal-audits/:id" element={<InternalAuditDetailPage />} />
        </Routes>
      </MemoryRouter>
    </App>,
  );
  fireEvent.click(await screen.findByRole("tab", { name: "Findings" }));
  await screen.findByText("Fixture finding");
  expect(chart.setOption).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("tab", { name: "Audit Report" }));
  await waitFor(() => expect(chart.setOption).toHaveBeenCalledWith(expect.objectContaining({
    series: [expect.objectContaining({ type: "pie", data: [expect.objectContaining({ value: 1 })] })],
  })));
  unmount();
  expect(chart.dispose).toHaveBeenCalledOnce();
});
