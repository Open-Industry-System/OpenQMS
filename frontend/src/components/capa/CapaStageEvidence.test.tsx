import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { listCapaParticipants, listVerifications } from "../../api/capa";
import {
  listCorrectiveActions, listEffectivenessVerifications, recordCorrectiveAction, recordEffectivenessVerification,
} from "../../api/capaStageEvidence";
import type { Verification } from "../../types";
import D5CorrectiveActions from "./D5CorrectiveActions";
import D6EffectivenessVerifications from "./D6EffectivenessVerifications";

vi.mock("../../api/capa", () => ({ listCapaParticipants: vi.fn(), listVerifications: vi.fn() }));
vi.mock("../../api/capaStageEvidence", () => ({
  listCorrectiveActions: vi.fn(), recordCorrectiveAction: vi.fn(),
  listEffectivenessVerifications: vi.fn(), recordEffectivenessVerification: vi.fn(),
}));

const reportId = "capa-42";
const timestamp = "2026-12-02T08:00:00.000Z";

function change(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label, { exact: true }), { target: { value } });
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(listCorrectiveActions).mockResolvedValue([]);
  vi.mocked(listEffectivenessVerifications).mockResolvedValue([]);
});

describe("CAPA 正式阶段证据", () => {
  it("只读用户可加载历史，页面不请求责任人名单或提供写入口", async () => {
    render(<>
      <D5CorrectiveActions capaId={reportId} canEdit={false} />
      <D6EffectivenessVerifications capaId={reportId} canEdit={false} />
    </>);
    await waitFor(() => expect(listCorrectiveActions).toHaveBeenCalledWith(reportId, expect.any(AbortSignal)));
    expect(listEffectivenessVerifications).toHaveBeenCalledWith(reportId);
    expect(listCapaParticipants).not.toHaveBeenCalled();
    expect(listVerifications).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "新增措施" })).toBeNull();
    expect(screen.queryByRole("button", { name: /登记/ })).not.toBeInTheDocument();
  });

  it("D5 不依赖 AI 或已有措施，首次新增可取消，切到只读后不能再写", async () => {
    vi.mocked(listVerifications).mockResolvedValue([]);
    vi.mocked(listCapaParticipants).mockResolvedValue([]);
    const page = render(<D5CorrectiveActions capaId={reportId} canEdit measuresLoading />);
    const add = () => screen.getByRole("button", { name: "新增措施" });
    expect(add()).toBeEnabled();
    expect(screen.queryByLabelText("纠正措施")).toBeNull();
    fireEvent.click(add());
    expect(screen.getAllByLabelText("纠正措施")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: /取\s*消/ }));
    expect(screen.queryByLabelText("纠正措施")).toBeNull();
    page.rerender(<D5CorrectiveActions capaId={reportId} canEdit />);
    await screen.findByText("暂无永久纠正措施");
    fireEvent.click(add());
    expect(screen.getByLabelText("纠正措施")).toHaveValue("");
    expect(screen.getByRole("button", { name: "保存措施" })).toBeDisabled();
    page.rerender(<D5CorrectiveActions capaId={reportId} canEdit={false} />);
    expect(screen.queryByLabelText("纠正措施")).toBeNull();
    expect(screen.queryByRole("button", { name: "新增措施" })).toBeNull();
    expect(recordCorrectiveAction).not.toHaveBeenCalled();
  });

  it("D5 只能选择通过的根因并保存选定责任人", async () => {
    const verifiedCause: Verification = {
      verification_id: "verified-root", capa_id: reportId, root_cause_text: "定位销磨损", method: null,
      result: null, is_verified: true, conclusion: "passed", evidence_attachments: [], source_ref: null,
      verified_by: "reviewer", verified_at: timestamp, created_at: timestamp,
    };
    vi.mocked(listVerifications).mockResolvedValue([
      verifiedCause,
      { ...verifiedCause, verification_id: "denied-root", root_cause_text: "未经验证的假设", conclusion: "failed" },
    ]);
    vi.mocked(listCapaParticipants).mockResolvedValue([{ user_id: "owner", display_name: "林艳", username: "lin" }]);
    vi.mocked(recordCorrectiveAction).mockImplementation(async (_, data) => {
      const record = { ...data, action_id: "action", cause: verifiedCause.root_cause_text, created_at: timestamp };
      vi.mocked(listCorrectiveActions).mockResolvedValue([record]);
      return record;
    });

    render(<D5CorrectiveActions capaId={reportId} canEdit />);
    fireEvent.click(screen.getByRole("button", { name: "新增措施" }));
    const save = await screen.findByRole("button", { name: "保存措施" });
    await waitFor(() => expect(save).toBeEnabled());
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "已确认根因" }));
    expect(screen.queryByText("未经验证的假设")).not.toBeInTheDocument();
    fireEvent.click(await screen.findByText("定位销磨损", { selector: ".ant-select-item-option-content" }));
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "责任人" }));
    fireEvent.click(await screen.findByText("林艳", { selector: ".ant-select-item-option-content" }));
    change("纠正措施", "更换磨损定位销");
    change("计划完成日期", "2026-12-12");
    change("实施工序或范围", "换模工序");
    change("验证方法", "量测换模后首件直径");
    fireEvent.click(save);

    await waitFor(() => expect(recordCorrectiveAction).toHaveBeenCalledWith(reportId, {
      verification_id: "verified-root", owner_id: "owner", description: "更换磨损定位销",
      planned_date: "2026-12-12", process_step: "换模工序", verification_method: "量测换模后首件直径",
    }, expect.any(AbortSignal)));
    expect(await screen.findByText("更换磨损定位销")).toBeVisible();
    expect(screen.queryByLabelText("纠正措施")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "新增措施" }));
    expect(screen.getByLabelText("纠正措施")).toHaveValue("");
  });

  it("D5 失去验证读取权后移除根因，保留手工草稿并禁止提交", async () => {
    vi.mocked(listCapaParticipants).mockResolvedValue([{ user_id: "owner", display_name: "林艳", username: "lin" }]);
    vi.mocked(listVerifications).mockResolvedValueOnce([{
      verification_id: "verified-root", capa_id: reportId, root_cause_text: "定位销磨损", method: null,
      result: null, is_verified: true, conclusion: "passed", evidence_attachments: [], source_ref: null,
      verified_by: "reviewer", verified_at: timestamp, created_at: timestamp,
    }]).mockRejectedValue(new Error("403"));
    render(<D5CorrectiveActions capaId={reportId} canEdit />);
    fireEvent.click(screen.getByRole("button", { name: "新增措施" }));
    const field = await screen.findByLabelText("纠正措施");
    fireEvent.change(field, { target: { value: "手工草稿" } });
    fireEvent.mouseDown(await screen.findByRole("combobox", { name: "已确认根因" }));
    fireEvent.click(await screen.findByText("定位销磨损", { selector: ".ant-select-item-option-content" }));
    await screen.findByText(/无法读取已确认根因/, {}, { timeout: 4000 });
    expect(screen.queryByText("定位销磨损")).toBeNull();
    expect(screen.getByLabelText("纠正措施")).toHaveValue("手工草稿");
    expect(screen.getByRole("button", { name: "保存措施" })).toBeDisabled();
    expect(recordCorrectiveAction).not.toHaveBeenCalled();
  });

  it("D6 保存独立实测批次、实施出处和本地时间，展示后端判定", async () => {
    vi.mocked(recordEffectivenessVerification).mockImplementation(async (_, data) => ({
      ...data, verification_id: "effectiveness", result: "failed", issues: ["合格验证批次不足"], recorded_at: timestamp,
    }));
    render(<D6EffectivenessVerifications capaId={reportId} canEdit partNo="PV-42" partRevision="B" />);
    const save = screen.getByRole("button", { name: "登记效果验证" });
    await waitFor(() => expect(save).toBeEnabled());
    change("实际实施时间（本地时间）", "2026-12-02T08:00");
    change("实施证据出处", "  装配变更单 ECO-7\n\n工装更换记录  ");
    change("工序", "换模");
    change("最少验证批数", "2");
    change("每批最小样本数", "5");
    change("每批允许不合格数", "0");
    change("直径下限（mm）", "9.5");
    change("直径上限（mm）", "10.2");
    change("实测批号", "PV-001");
    change("量测时间（本地时间）", "2026-12-02T09:00");
    change("实测工序", "换模");
    change("实际样本数", "5");
    change("实际不合格数", "0");
    change("首件实测直径（mm）", "10.1");
    change("原始量测出处", "检验记录 INS-7");
    fireEvent.click(save);

    await waitFor(() => expect(recordEffectivenessVerification).toHaveBeenCalledWith(reportId, {
      implemented_at: new Date("2026-12-02T08:00").toISOString(),
      implementation_references: ["装配变更单 ECO-7", "工装更换记录"],
      criteria: {
        part_no: "PV-42", spec_revision: "B", process_step: "换模", minimum_lots: 2, minimum_sample_per_lot: 5,
        max_nonconforming_per_lot: 0, diameter_lower_mm: 9.5, diameter_upper_mm: 10.2,
      },
      lots: [{
        lot_no: "PV-001", measured_at: new Date("2026-12-02T09:00").toISOString(), part_no: "PV-42",
        spec_revision: "B", process_step: "换模", sample_qty: 5, nonconforming_qty: 0,
        first_article_diameter_mm: 10.1, reference: "检验记录 INS-7",
      }],
    }));
    expect(await screen.findByText("验证未通过")).toBeVisible();
    expect(screen.getByText("合格验证批次不足")).toBeVisible();
  });
});
