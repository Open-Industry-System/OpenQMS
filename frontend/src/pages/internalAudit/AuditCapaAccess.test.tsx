import { App } from "antd";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { expect, it, vi } from "vitest";
import CustomerAuditDetailPage from "../customerAudit/CustomerAuditDetailPage";
import InternalAuditDetailPage from "./InternalAuditDetailPage";

const access = vi.hoisted(() => ({ capa: 0 }));
vi.mock("../../hooks/usePermission", () => ({
  usePermission: () => ({
    canEdit: (key: string) => key === "audit" || key === "customer_audit",
    canApprove: () => false,
    canView: (key: string) => key !== "capa" || access.capa >= 1,
    canCreate: (key: string) => key !== "capa" || access.capa >= 2,
  }),
}));
vi.mock("../../api/auth", () => ({ listUsers: async () => [] }));
vi.mock("../../api/audit", () => ({
  getAuditPlan: async () => ({
    audit_id: "example", status: "in_progress", checklist: [], team_members: [],
  }),
  listInternalAuditReports: async () => [],
  listInternalAuditParticipants: async () => [],
  listAuditFindings: async () => ({
    items: [
      { finding_id: "one", finding_type: "major_nc", status: "open", description: "Unlinked" },
      { finding_id: "two", finding_type: "major_nc", status: "open", description: "Linked", capa_ref_id: "report" },
    ],
  }),
}));

it.each(["internal", "customer"])("gates %s audit CAPA links and creation separately", async (category) => {
  const Page = category === "internal" ? InternalAuditDetailPage : CustomerAuditDetailPage;
  const view = () => (
    <App>
      <MemoryRouter initialEntries={["/example"]}>
        <Routes><Route path="/:id" element={<Page />} /></Routes>
      </MemoryRouter>
    </App>
  );
  access.capa = 0;
  const { rerender, unmount } = render(view());
  if (category === "internal") fireEvent.click(await screen.findByRole("tab", { name: "Findings" }));
  await screen.findByText("Unlinked");
  const action = (label: string, name: RegExp) =>
    within(screen.getByText(label).closest("tr")!).queryByRole("button", { name });
  expect(action("Unlinked", /CAPA/)).toBeNull();
  expect(action("Linked", /View/)).toBeNull();
  access.capa = 1;
  rerender(view());
  expect(action("Unlinked", /CAPA/)).toBeNull();
  expect(action("Linked", /View/)).toBeInTheDocument();
  access.capa = 2;
  rerender(view());
  expect(action("Unlinked", /CAPA/)).toBeInTheDocument();
  unmount();
});
