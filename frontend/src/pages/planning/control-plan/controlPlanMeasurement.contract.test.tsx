import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { App } from "antd";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { getControlPlan, updateControlPlan } from "../../../api/controlPlan";
import type { ControlPlan } from "../../../types";
import ControlPlanEditorPage from "./ControlPlanEditorPage";

vi.mock("../../../api/controlPlan", () => ({
  getControlPlan: vi.fn(),
  updateControlPlan: vi.fn(),
}));
vi.mock("../../../api/specialCharacteristic", () => ({
  getCPSyncStatus: vi.fn().mockResolvedValue({ items: [] }),
}));
vi.mock("../../../hooks/usePermission", () => ({
  usePermission: () => ({ canEdit: () => true, canApprove: () => false }),
}));
vi.mock("../../../hooks/useCollaboration", () => ({
  useCollaboration: () => ({
    activeUsers: [],
    isSyncing: false,
    startEditing: vi.fn(),
    stopEditing: vi.fn(),
  }),
}));
vi.mock("../../../components/control-plan/ValidationPanel", () => ({
  default: () => null,
}));

function openMeasurementPlan() {
  const plan: ControlPlan = {
    cp_id: "cp-pv42", document_no: "CP-PV42", title: "泵体装配",
    fmea_ref_id: null, product_line_code: "PV-42", status: "draft", version: 1,
    phase: "production", part_no: "PV-42", part_name: "泵体",
    contact_info: "林艳", drawing_rev: "B", org_factory: "苏州工厂", core_group: "工艺、质量",
    sync_pending: false, lock_version: 0, created_by: "engineer", updated_by: null, approved_by: null,
    created_at: "2026-12-01T00:00:00Z", updated_at: "2026-12-01T00:00:00Z", approved_at: null,
    items: [{
      item_id: "measure-pc-20", step_no: "OP20", process_name: "密封圈装配",
      equipment: "导向工装", characteristic_no: "PC-20", product_characteristic: "",
      process_characteristic: "导向套定位间隙", special_class: "",
      specification_tolerance: "≤ 0.10 mm", evaluation_method: "塞规",
      sample_size: "1 件", sample_frequency: "换班及换工装后",
      control_method: "记录量测值，合格后放行",
      reaction_plan: "超限时停用工装并隔离在制品，由质量复核后恢复",
      source_fmea_node_id: null, source_characteristic_ref: null,
      sort_order: 0, gauge_id: "gauge-pc20", spc_chart_id: "chart-pc20",
    }],
  };
  vi.mocked(getControlPlan).mockResolvedValue(plan);
  vi.mocked(updateControlPlan).mockImplementation(async (_, changes) => ({
    ...plan, items: changes.items ?? plan.items,
  }));
  render(
    <App>
      <MemoryRouter initialEntries={["/control-plans/cp-pv42"]}>
        <Routes>
          <Route path="/control-plans/:id" element={<ControlPlanEditorPage />} />
        </Routes>
      </MemoryRouter>
    </App>,
  );
}

function impactNotice() {
  const notices = ["dialog", "alertdialog", "alert", "status"]
    .flatMap(role => screen.queryAllByRole(role));
  return notices.find(node => /SPC|控制图/i.test(node.textContent ?? ""));
}

describe("CP-14 量测关联的变更提示", () => {
  it.each(["删除控制项", "改变量测方法"] as const)("%s时提示量具、SPC 与历史证据", async action => {
    openMeasurementPlan();
    const characteristic = await screen.findByDisplayValue("导向套定位间隙");
    const row = within(characteristic.closest("tr")!);
    if (action === "删除控制项") {
      fireEvent.click(row.getByRole("button", { name: /删除|delete/i }));
    } else {
      const method = row.getByDisplayValue("塞规");
      fireEvent.change(method, { target: { value: "位移传感器" } });
      fireEvent.blur(method);
    }
    if (!impactNotice()) {
      fireEvent.click(screen.getByRole("button", { name: /保存|save/i }));
    }

    await waitFor(() => {
      const impact = impactNotice();
      expect(impact, "变更关联控制项应提示受影响的 SPC 控制图").toBeDefined();
      expect(impact).toHaveTextContent(/量具|塞规|gauge/i);
      expect(impact).toHaveTextContent(/历史证据|历史记录|historical (?:evidence|records)/i);
    });
  });
});
