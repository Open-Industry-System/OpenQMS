import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { expect, it, vi } from "vitest";
import SCDetailPage from "./SCDetailPage";

const getSC = vi.hoisted(() => vi.fn());
vi.mock("../../../api/specialCharacteristic", () => ({ getSC }));
vi.mock("../../../hooks/usePermission", () => ({
  usePermission: () => ({ canEdit: () => true, canApprove: () => true }),
}));

it.each(["pending", "rejected", "submitted", "approved"])(
  "protects the original specification even for an approver (%s)", async (status) => {
    getSC.mockResolvedValue({
      sc_id: "1", sc_code: "SC-1", sc_name: "Gauge", sc_type: "CC", source_type: "PFMEA",
      is_safety_related: true, safety_approval_status: status, spec_requirement: "10 mm",
    });
    render(
      <MemoryRouter initialEntries={["/special-characteristics/1"]}>
        <Routes><Route path="/special-characteristics/:id" element={<SCDetailPage />} /></Routes>
      </MemoryRouter>,
    );
    const spec = await screen.findByDisplayValue("10 mm");
    const frozen = status === "submitted" || status === "approved";
    expect(spec.hasAttribute("disabled")).toBe(frozen);
    expect(Boolean(screen.queryByLabelText("save"))).toBe(!frozen);
  },
);
