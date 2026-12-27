import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import SCListPage from "./SCListPage";

const permissions = vi.hoisted(() => ({ canEdit: vi.fn() }));
vi.mock("../../../hooks/usePermission", () => ({ usePermission: () => permissions }));
vi.mock("../../../api/specialCharacteristic", () => ({
  listSCs: async () => ({
    total: 3,
    items: [null, "submitted", "approved"].map((status, i) => ({
      sc_id: String(i), sc_code: "SC-" + i, sc_name: "Gauge", sc_type: "CC",
      source_type: "PFMEA", is_safety_related: Boolean(status), safety_approval_status: status,
    })),
  }),
}));

it.each([true, false])("limits delete actions to editable, unfrozen rows (edit=%s)", async (edit) => {
  permissions.canEdit.mockReturnValue(edit);
  render(<MemoryRouter><SCListPage /></MemoryRouter>);
  for (const index of [0, 1, 2]) {
    const cell = await screen.findByText("SC-" + index);
    const row = within(cell.closest("tr")!);
    expect(Boolean(row.queryByLabelText("delete"))).toBe(edit && index === 0);
  }
});
