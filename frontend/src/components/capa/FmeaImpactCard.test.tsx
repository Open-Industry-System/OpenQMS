import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { App } from "antd";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { getImpactOverview, pfmeaImpactClient, saveImpactDecision, setImpactMapping } from "../../api/pfmeaImpact";
import type { FileImpact } from "../../types/fmeaImpact";
import { ImpactHandoff } from "../fmea/ImpactHandoff";
import { useFmeaImpact } from "./FmeaImpactCard";

vi.mock("../../api/pfmeaImpact", () => ({
  getImpactOverview: vi.fn(), saveImpactDecision: vi.fn(), setImpactMapping: vi.fn(), pfmeaImpactClient: { readEvidence: vi.fn() },
}));

function Report() {
  const { card, summary, detail } = useFmeaImpact("report");
  return <>{summary}{card}{detail}</>;
}
const open = () => render(<App><MemoryRouter><Report /></MemoryRouter></App>);

const design: FileImpact = {
  taskId: "design", resultId: "first", fmeaId: "doc-1", type: "DFMEA", documentNo: "DF-01", title: "连接结构",
  status: "completed", canDecide: true, canEdit: true, canResolve: false, decisions: [], approvedVersionLabel: "v1.0",
  summary: "缺少刚度校验", rootCause: "设计刚度不足", verification: "复现试验",
  review: {
    reportVersionLabel: "private", approvedVersionLabel: "v1.0", freshness: "current", conclusion: "impact_found",
    measures: [{ text: "增加支撑", conclusion: "impact_found", reason: "刚度偏低", currentControls: ["静态校验"],
      facts: ["private"], adjustments: ["动态校验"], gaps: [], measureId: "private", formalRevision: null,
      evidence: [{ label: "DFMEA v1.0 · private", id: "source" }] }],
  },
};
const process: FileImpact = {
  ...design, taskId: "process", fmeaId: "doc-2", type: "PFMEA", documentNo: "PF-02", title: "支架安装",
};
const saved = { by: "郑工", reason: "查验记录", at: "2026-12-28T00:00:00Z" };

describe("Report FMEA impact", () => {
  beforeEach(() => vi.clearAllMocks());
  afterEach(() => vi.useRealTimers());

  it("confirms one approved document without granting runtime access and hides revoked links", async () => {
    const candidate = {
      ...design, versionId: "v1", versionLabel: "v1.0", basis: "图纸 B → APQP 055",
      token: "first", confirmed: false, canChange: true, enrolled: false,
    };
    vi.mocked(getImpactOverview).mockResolvedValueOnce({ enabled: true, candidates: [
      candidate, { ...candidate, documentNo: "DF-02", token: "second", canChange: false },
    ] }).mockResolvedValue({ enabled: false });
    vi.mocked(setImpactMapping).mockResolvedValue(undefined);
    open();
    expect(await screen.findByText("FMEA · 2 份待确认关联")).toBeVisible();
    expect(screen.getAllByText(/待宿主登记/)).toHaveLength(2);
    expect(screen.getAllByText(/图纸 B/)).toHaveLength(2);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "确认关联" })); });
    expect(setImpactMapping).toHaveBeenCalledWith("report", {
      fmeaId: "doc-1", versionId: "v1", token: "first", confirm: true,
    }, expect.any(AbortSignal));
    expect(screen.queryByText(/图纸 B/)).toBeNull();
  });

  it("requires a reason and records only the chosen file", async () => {
    vi.mocked(getImpactOverview).mockResolvedValueOnce({ enabled: true, items: [design, process] })
      .mockResolvedValue({ enabled: true, items: [
        { ...design, decisions: [{ ...saved, choice: "verify" }] }, process,
      ] });
    open();
    await screen.findByText("FMEA · 2 份待决策");
    fireEvent.click(within(screen.getByRole("article", { name: "DF-01" })).getByText("判断是否更新"));
    expect(screen.getByText("静态校验")).toBeInTheDocument();
    expect(screen.getByText("动态校验")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("private");
    expect(saveImpactDecision).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("radio", { name: "待核实" }));
    const save = screen.getByRole("button", { name: "保存决定" });
    expect(save).toBeDisabled();
    fireEvent.change(screen.getByRole("textbox"), { target: { value: " 查验记录 " } });
    fireEvent.click(save);
    await screen.findByText("FMEA · 1 份待决策");
    expect(saveImpactDecision).toHaveBeenCalledWith("report", {
      taskId: "design", resultId: "first", choice: "verify", reason: "查验记录", expectedCount: 0,
    }, expect.any(AbortSignal));
    expect(screen.getByText("继续核实")).toBeInTheDocument();
  });

  it("ties a subsequent risk confirmation to the new approved version", async () => {
    vi.mocked(getImpactOverview).mockResolvedValue({ enabled: true, items: [{
      ...design, status: "stale", canDecide: false, canResolve: true, latestVersionId: "new-approval",
      latestVersionLabel: "v2.0", revision: "approved", decisions: [{ ...saved, choice: "update" }],
    }] });
    open();
    fireEvent.click(await screen.findByText("核对新版"));
    expect(screen.queryByRole("radio", { name: "需要更新" })).toBeNull();
    fireEvent.click(screen.getByRole("radio", { name: "风险已确认处理" }));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "新记录" } });
    fireEvent.click(screen.getByText("保存决定"));
    expect(saveImpactDecision).toHaveBeenCalledWith("report", {
      taskId: "design", resultId: "first", choice: "resolved", reason: "新记录",
      latestVersionId: "new-approval", expectedCount: 1,
    }, expect.any(AbortSignal));
  });

  it("only displays the selected current update in the editor and clears it after revocation", async () => {
    vi.useFakeTimers();
    const source = { reportId: "report", taskId: design.taskId, resultId: "first", versionId: "approved" };
    const file: FileImpact = { ...design, latestVersionId: source.versionId, decisions: [{ ...saved, choice: "update" }] };
    vi.mocked(getImpactOverview)
      .mockResolvedValueOnce({ enabled: true, items: [{ ...file, latestVersionId: "newer" }] })
      .mockResolvedValueOnce({ enabled: true, reportNo: "8D-0042", items: [process, file] })
      .mockResolvedValue({ enabled: false });
    await act(async () => {
      render(<MemoryRouter><ImpactHandoff source={source} fmeaId="doc-1" /></MemoryRouter>);
    });
    expect(screen.queryByText(/动态校验/)).toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(2600); });
    expect(screen.getByText(/建议调整 · 动态校验/)).toBeInTheDocument();
    expect(screen.getByText(/修订说明 · 查验记录/)).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(2600); });
    expect(screen.queryByText(/动态校验|8D-0042|查验记录/)).toBeNull();
  });

  it("announces newly completed files only once across a temporary empty poll", async () => {
    vi.useFakeTimers();
    vi.mocked(getImpactOverview)
      .mockResolvedValueOnce({ enabled: true, items: [] })
      .mockResolvedValueOnce({ enabled: true, items: [design] })
      .mockResolvedValueOnce({ enabled: true, items: [] })
      .mockResolvedValue({ enabled: true, items: [design] });
    const info = vi.fn();
    const app = { message: { info, destroy: vi.fn() } } as unknown as ReturnType<typeof App.useApp>;
    const useApp = vi.spyOn(App, "useApp").mockReturnValue(app);
    await act(async () => { open(); });
    await act(async () => { await vi.advanceTimersByTimeAsync(2700); });
    expect(info).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(5500); });
    expect(screen.getByText("判断是否更新")).toBeInTheDocument();
    useApp.mockRestore();
    expect(info).toHaveBeenCalledTimes(1);
  });

  it("withdraws evidence and dismisses the drawer when a source is revoked, ignoring late reads", async () => {
    vi.useFakeTimers();
    vi.mocked(getImpactOverview).mockResolvedValueOnce({ enabled: true, items: [{ ...design, canDecide: false }] })
      .mockResolvedValue({ enabled: true, items: [] });
    let finish!: (value: { label: string; text: string }) => void;
    vi.mocked(pfmeaImpactClient.readEvidence!).mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    await act(async () => { open(); });
    fireEvent.click(screen.getByText("查看依据"));
    expect(screen.queryByText("保存决定")).toBeNull();
    fireEvent.click(screen.getByText(/查看依据 1/));
    await act(async () => { await vi.advanceTimersByTimeAsync(2600); });
    await act(async () => finish({ label: "private", text: "敏感原文" }));
    for (const value of ["DF-01", "设计刚度不足", "敏感原文", "FMEA 影响评估"]) {
      expect(document.body.textContent).not.toContain(value);
    }
  });
});
