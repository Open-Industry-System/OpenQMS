import { render, screen, fireEvent, act, waitFor, cleanup, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, it, expect, vi } from "vitest";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { useAuthStore } from "../../store/authStore";
import { AgentTaskProvider, useAgentTaskContext } from "./AgentTaskContext";
import AgentSidebar from "./AgentSidebar";
import AgentSharedResultPage from "./AgentSharedResultPage";
import { InvestigationRow, StartInvestigation } from "../../pages/dashboard/WorkbenchInvestigation";
import { listCAPAs } from "../../api/capa";
vi.mock("../../api/capa", async () => ({ ...await vi.importActual("../../api/capa"), listCAPAs: vi.fn() }));
import type { ActivityPage } from "../../types/agentTask";
import * as api from "../../api/agentTasks";
import * as proposals from "../../api/d5Proposals";
import { pfmeaImpactAvailable, pfmeaImpactClient } from "../../api/pfmeaImpact";
vi.mock("../../api/pfmeaImpact", () => ({
  pfmeaImpactAvailable: vi.fn(),
  pfmeaImpactClient: { listTargets: vi.fn(), listResults: vi.fn() },
}));
vi.mock('../../api/fmea',()=>({listFMEAs:vi.fn().mockImplementation(async()=>({items:[{fmea_id:a,title:'已授权FMEA',document_no:'F-1'}],total:1,page:1,page_size:20})),getFMEA:vi.fn().mockResolvedValue({graph_data:{nodes:[{id:'cause-A',type:'FailureCause',name:'磨损'}]}})}));
vi.mock("../../api/d5Proposals",()=>({listD5Proposals:vi.fn(),listTaskD5Proposals:vi.fn(),listD5Measures:vi.fn(),checkpointProposals:vi.fn()}));
vi.mock("../../api/agentTasks", async () => ({
  ...await vi.importActual("../../api/agentTasks"),
  getTaskAvailability: vi.fn(),
  listTaskInstallations: vi.fn(),
  listTasks: vi.fn(),
  getTaskActivity: vi.fn(),
  getTask: vi.fn(),
  getSharedResult: vi.fn(),
  listTaskDraftRequests: vi.fn().mockResolvedValue({ approval_mode: "manual", items: [], total: 0, page: 1, page_size: 10 }),
  createTask: vi.fn(),
  listIqcEvidence: vi.fn(),
  startIqcEvidence: vi.fn(),
  listSCARDrafts: vi.fn().mockResolvedValue([]),
  listSCARBatches: vi.fn().mockResolvedValue([]),
  appendTaskMessage: vi.fn(),
  controlTask: vi.fn(),
  listModelDeployments: vi.fn(),
  getTaskWorkflow: vi.fn(),
  listTaskD5Checkpoints: vi.fn(),
  launchTask: vi.fn()
}));
vi.mock("./AgentTaskAttachments", () => ({
  default: ({ taskId }: { taskId: string }) => <div data-testid="task-attachments">附件任务 {taskId}</div>
}));
const a = "00000000-0000-4000-8000-000000000001", b = "00000000-0000-4000-8000-000000000002", run = "00000000-0000-4000-8000-000000000003";
const task = {
  task_id: a,
  target_capa_id: a,
  factory_id: a,
  preferred_installation_id: a,
  status: "ready" as const,
  approval_mode: "manual" as const,
  created_at: "2026-10-01T00:00:00Z",
  updated_at: "2026-10-01T00:00:00Z"
};
const page = {
  task_id: a,
  task_status: "ready" as const,
  run_id: run,
  run_status: "active" as const,
  lease_epoch: 3,
  window_end_sequence: 0,
  next_before_sequence: null,
  items: []
};
function TestPage({ report = a }: {
  report?: string;
}) {
  const ctx = useAgentTaskContext(report);
  const location = useLocation();
  return <>
    <button onClick={() => ctx?.selectTask(task)}>选择 A</button>
    <span>页面 {report}</span>
    <span>地址 {location.pathname}</span>
    <span>选中任务 {ctx?.selectedTask?.task_id ?? "无"}</span>
  </>;
}
function Harness({ report = a }: {
  report?: string | null;
}) {
  return <MemoryRouter>
    <AgentTaskProvider>
      <AgentSidebar />
      {report !== null && <TestPage report={report} />}
    </AgentTaskProvider>
  </MemoryRouter>;
}
async function beginCreate() {
  if (!screen.queryByRole("dialog")) fireEvent.click(await screen.findByRole("button", { name: "Agent 任务" }));
  const drawer = within(await screen.findByRole("dialog", { name: "Agent 任务" }));
  fireEvent.click(await drawer.findByRole("button", { name: "以本报告创建任务" }));
}
async function select() {
  await waitFor(() => expect(screen.getByRole("button", { name: "Agent 任务" })).toBeInTheDocument());
  fireEvent.click(screen.getByRole("button", { name: "选择 A" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "暂停" })).toBeEnabled());
}

it("opens owned tasks without offering a new task after start permission is withdrawn", async () => {
  useAuthStore.setState({ user: { user_id: "u1", permissions: { agent_task: 0 } } as any, token: "jwt" });
  render(<Harness />);
  await waitFor(() => expect(screen.getByRole("button", { name: "Agent 任务" })).toBeInTheDocument());
  fireEvent.click(screen.getByRole("button", { name: "Agent 任务" }));
  await screen.findByRole("dialog");
  expect(screen.queryByRole("button", { name: "以本报告创建任务" })).not.toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "创建任务" })).not.toBeInTheDocument();
  expect(api.listTaskInstallations).not.toHaveBeenCalled();
  await select();
});

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  localStorage.setItem("access_token", "jwt");
  useAuthStore.setState({ user: { user_id: "u1", permissions: { agent_task: 2 } } as any, token: "jwt" });
  vi.mocked(api.getTaskAvailability).mockResolvedValue({ enabled: true });
  vi.mocked(pfmeaImpactAvailable).mockResolvedValue({ available: false, canGenerate: false });
  vi.mocked(pfmeaImpactClient.listResults!).mockResolvedValue({ items: [], hasMore: false });
  vi.mocked(api.listTasks).mockResolvedValue({
    items: [task],
    total: 1,
    page: 1,
    page_size: 20
  });
  vi.mocked(api.listTaskInstallations).mockResolvedValue({ items: [{ installation_id: a, plugin_key: "readonly", plugin_version: "1.0" }] });
  vi.mocked(proposals.listTaskD5Proposals).mockResolvedValue({items:[{proposal_id:b,task_id:a,original_text:"旧建议",state:"pending",basis_current:true,can_adopt:true,can_withdraw:true,created_at:task.created_at}],total:1,page:1,page_size:20});
  vi.mocked(api.listTaskD5Checkpoints).mockResolvedValue({items:[],total:0,page:1,page_size:20});
  vi.mocked(proposals.listD5Measures).mockResolvedValue({legacy_text:null,items:[],total:0,page:1,page_size:20});
  vi.mocked(proposals.checkpointProposals).mockResolvedValue([]);
  vi.mocked(api.getTaskActivity).mockResolvedValue(page);
  vi.mocked(api.listModelDeployments).mockResolvedValue({items:[{deployment_id:a,name:"模型甲",version:"1",kind:"local",profile:"model_d5_proposal_r6_v1"},{deployment_id:b,name:"模型乙",version:"2",kind:"cloud",profile:"model_d5_proposal_r6_v1"}]});
  vi.mocked(api.getTaskWorkflow).mockResolvedValue({status:"waiting",question:"请补充",checkpoint_id:null});
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});
describe("report-bound PFMEA impact", () => {
  it("checks availability only inside an open report drawer and hides the disabled pilot", async () => {
    render(<Harness />);
    const trigger = await screen.findByRole("button", { name: "Agent 任务" });
    expect(pfmeaImpactAvailable).not.toHaveBeenCalled();

    fireEvent.click(trigger);
    await waitFor(() => expect(pfmeaImpactAvailable).toHaveBeenCalledWith(a, expect.any(AbortSignal)));
    expect(screen.queryByRole("region", { name: "Assess PFMEA impact" })).not.toBeInTheDocument();
    expect(pfmeaImpactClient.listTargets).not.toHaveBeenCalled();
    expect(pfmeaImpactClient.listResults).not.toHaveBeenCalled();
  });

  it("loads authorized history for a reviewer without opening a generic task creation form", async () => {
    useAuthStore.setState({ user: { user_id: "reviewer", permissions: { agent_task: 0 } } as any, token: "jwt" });
    vi.mocked(pfmeaImpactAvailable).mockResolvedValue({ available: true, canGenerate: false });
    vi.mocked(pfmeaImpactClient.listResults!).mockResolvedValue({
      items: [{
        taskId: a, resultId: b, approvedVersionLabel: "v3.0", freshness: "stale", createdAt: task.created_at,
      }],
      hasMore: false,
    });

    render(<Harness />);
    fireEvent.click(await screen.findByRole("button", { name: "Agent 任务" }));
    await screen.findByRole("combobox", { name: "Assessment history" });
    expect(pfmeaImpactClient.listResults).toHaveBeenCalledWith(a, { page: 1, pageSize: 20 }, expect.any(AbortSignal));
    expect(pfmeaImpactClient.listTargets).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Start assessment" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "以本报告创建任务" })).not.toBeInTheDocument();
  });
});
describe("global user task sidebar", () => {
  it("starts a separate IQC inspection only from explicitly reviewed versions and reuses a retry key", async () => {
    useAuthStore.setState({ user: { user_id: "u1", permissions: { agent_task: 2, iqc: 1, capa: 1, fmea: 3, scar: 3 } } as any });
    vi.mocked(api.listTaskInstallations).mockResolvedValue({ items: [
      { installation_id: a, plugin_key: "openqms.local-d4-metadata", plugin_version: "1.0.0" },
    ] });
    const sources: api.InspectionOption["sources"] = [
      { kind: "IQC", label: "IQC-42 · L1120", version: "1".repeat(64) },
      { kind: "供应商", label: "SUP-28", version: "2".repeat(64) },
      { kind: "PFMEA", label: "PF-42 v5", version: "3".repeat(64) },
      { kind: "控制计划", label: "CP-42 v6", version: "4".repeat(64) },
    ];
    vi.mocked(api.listIqcEvidence).mockResolvedValue([{ inspection_id: b, sources }]);
    vi.mocked(api.startIqcEvidence).mockRejectedValueOnce(new Error("offline")).mockResolvedValue(task);
    const fields = { task_id: a, run_id: run, data_class: "restricted" as const, payload: {
      explanations: [], support: [], opposition: [], missing_information: [], conditional_recommendations: [],
    } };
    const receipt = { source_capa_id: a, projection_digest: "a".repeat(64), data_class: "internal" as const };
    const capabilities = ["iqc.read_inspection", "supplier.read_quality", "fmea.read_failure_chain", "cp.read_characteristics"] as const;
    vi.mocked(api.getTaskActivity).mockResolvedValue({ ...page, window_end_sequence: 2, items: [
      { sequence: 1, kind: "result", created_at: task.created_at, data: { ...fields, result_id: a,
        sources: [a, b].map(receipt_id => ({ ...receipt, receipt_id, projection_id: "capa.d4.summary.masked.v1" as const })) } },
      { sequence: 2, kind: "result", created_at: task.created_at, data: { ...fields, result_id: b,
        sources: capabilities.map(projection_id => ({ ...receipt, receipt_id: crypto.randomUUID(), projection_id,
          source_object_id: projection_id === "iqc.read_inspection" ? b : a })) } },
    ] });
    render(<Harness />);
    await beginCreate();
    fireEvent.change(await screen.findByLabelText("已关联的拒收检验单"), { target: { value: b } });
    const start = screen.getByRole("button", {name: "发起独立取证任务"});
    expect(start).toBeDisabled();
    const cp = screen.getByRole("checkbox", {name: /CP-42/});
    expect(cp).toBeDisabled();
    for (const source of sources) fireEvent.click(screen.getByRole("checkbox", { name: new RegExp(source.label) }));
    expect(cp).toBeChecked();
    expect(api.startIqcEvidence).not.toHaveBeenCalled();
    fireEvent.click(start);
    await screen.findByText(/可用相同选择重试/);
    fireEvent.click(start);
    await screen.findByText("选中任务 " + a);
    const calls = vi.mocked(api.startIqcEvidence).mock.calls;
    expect(calls).toHaveLength(2);
    expect(calls[0][0]).toEqual({ report_id: a, installation_id: a, inspection_id: b,
      reviewed: sources.map(s => s.version), request_key: expect.any(String) });
    expect(calls[1][0]).toEqual(calls[0][0]);
    expect(api.createTask).not.toHaveBeenCalled();
    await screen.findByRole("button", { name: "PFMEA 标题修订草稿" });
    vi.mocked(api.listSCARBatches).mockResolvedValueOnce([{
      result_id: b, inspection_id: b, supplier_id: a, supplier_no: "SUP-28", inspection_no: "IQC-42", lot_no: "L1120",
    }]);
    fireEvent.click(screen.getByRole("button", { name: "SCAR 草稿" }));
    expect(await screen.findByLabelText("来料检验")).toHaveValue(b);
    expect(api.listSCARBatches).toHaveBeenCalledWith(expect.objectContaining({ result_id: b }), expect.any(AbortSignal));
    expect(screen.getByRole("link", { name: "核对供应商" })).toHaveAttribute("href", "/suppliers/" + a);
  });

  it.each([401, 403, 404])("directory %s withdraws all activity immediately and ignores an outstanding old poll without a deny loop", async (status) => {
    vi.useFakeTimers();
    const restricted: ActivityPage = {
      ...page,
      window_end_sequence: 2,
      items: [
        {
          sequence: 1,
          kind: "message",
          created_at: task.created_at,
          data: {
            message_id: b,
            sequence: 1,
            author_id: a,
            content: "受限目录测试指令",
            data_class: "restricted",
            state: "received"
          },
        },
        {
          sequence: 2,
          kind: "result",
          created_at: task.created_at,
          data: {
            result_id: b,
            task_id: a,
            run_id: run,
            data_class: "restricted",
            payload: {
              explanations: ["受限目录测试结果"],
              support: [],
              opposition: [],
              missing_information: [],
              conditional_recommendations: []
            },
            sources: [{
              receipt_id: b,
              source_capa_id: a,
              projection_id: "capa.d4.summary.masked.v1",
              projection_digest: "a".repeat(64),
              data_class: "internal"
            }],
          },
        },
      ],
    };
    let resolveOld!: (value: ActivityPage) => void;
    const oldPoll = new Promise<ActivityPage>(resolve => {
      resolveOld = resolve;
    });
    let rejectDirectory!: (error: unknown) => void;
    const nextDirectory = new Promise<Awaited<ReturnType<typeof api.listTasks>>>((_, reject) => {
      rejectDirectory = reject;
    });
    vi.mocked(api.getTaskActivity).mockReset().mockResolvedValueOnce(restricted).mockReturnValueOnce(oldPoll);
    vi.mocked(api.listTasks).mockReset().mockRejectedValue({ response: { status } })
      .mockResolvedValueOnce({
        items: [task],
        total: 21,
        page: 1,
        page_size: 20
      }).mockReturnValueOnce(nextDirectory);
    render(<Harness />);
    await act(async () => {
      await Promise.resolve();
    });
    fireEvent.click(screen.getByRole("button", { name: "选择 A" }));
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.getByText("受限目录测试指令")).toBeInTheDocument();
    expect(screen.getByText("受限目录测试结果")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "暂停" })).toBeEnabled();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(api.getTaskActivity).toHaveBeenCalledTimes(2);
    const oldSignal = vi.mocked(api.getTaskActivity).mock.calls[1][2];
    fireEvent.click(screen.getByRole("button", { name: "下一页任务" }));
    await act(async () => {
      rejectDirectory({ response: { status } });
    });
    expect(screen.getByText("选中任务 无")).toBeInTheDocument();
    expect(screen.queryByText("受限目录测试指令")).toBeNull();
    expect(screen.queryByText("受限目录测试结果")).toBeNull();
    expect(screen.queryByRole("link", { name: `目标报告 ${a}` })).toBeNull();
    expect(screen.queryByRole("button", { name: "暂停" })).toBeNull();
    expect(screen.queryByRole("button", { name: "发送指令" })).toBeNull();
    expect(oldSignal?.aborted).toBe(true);
    await act(async () => {
      resolveOld(restricted);
      await Promise.resolve();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10000);
    });
    expect(screen.queryByText("受限目录测试指令")).toBeNull();
    expect(screen.queryByText("受限目录测试结果")).toBeNull();
    expect(api.getTaskActivity).toHaveBeenCalledTimes(2);
    expect(api.listTasks).toHaveBeenCalledTimes(3);
    expect(screen.getByRole("button", { name: "下一页任务" })).toBeDisabled();
  });
  it("mounts the selected task attachment panel after activity without changing runtime controls", async () => {
    render(<Harness />);
    await select();
    expect(screen.getByTestId("task-attachments")).toHaveTextContent(`附件任务 ${a}`);
    expect(screen.getByRole("button", { name: "暂停" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "发送指令" })).toBeDisabled();
  });
  it("follows the fixed report link through SPA navigation and retains the selected task", async () => {
    render(<Harness />);
    await select();
    fireEvent.click(screen.getByRole("link", { name: `目标报告 ${a}` }));
    await waitFor(() => expect(screen.getByText(`地址 /capa/${a}`)).toBeInTheDocument());
    expect(screen.getByRole("link", { name: `目标报告 ${a}` })).toBeInTheDocument();
  });
  it("A target persists across B navigation and factory/PL selection; JWT refresh preserves selection", async () => {
    const view = render(<Harness />);
    await select();
    view.rerender(<Harness report={b} />);
    act(() => useAuthStore.setState({ currentFactoryId: b }));
    await waitFor(()=>expect(screen.getByRole("link", { name: `目标报告 ${a}` })).toBeInTheDocument());
    act(() => {
      localStorage.setItem("access_token", "jwt2");
      useAuthStore.setState({ token: "jwt2" });
    });
    await waitFor(() => expect(screen.getByRole("link", { name: `目标报告 ${a}` })).toBeInTheDocument());
    expect(api.getTaskAvailability).toHaveBeenCalledTimes(1);
  });
  it("paginates only the current user task directory while preserving selected task", async () => {
    vi.mocked(api.listTasks).mockResolvedValueOnce({
      items: [task],
      total: 21,
      page: 1,
      page_size: 20
    }).mockResolvedValueOnce({
      items: [{ ...task, task_id: b, target_capa_id: b }],
      total: 21,
      page: 2,
      page_size: 20
    });
    render(<Harness />);
    await select();
    await waitFor(() => expect(screen.getByRole("button", { name: "下一页任务" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "下一页任务" }));
    await waitFor(() => expect(screen.getByText("任务目录第 2 页")).toBeInTheDocument());
    expect(api.listTasks).toHaveBeenLastCalledWith({ page: 2, page_size: 20 }, expect.any(AbortSignal));
    expect(screen.getByRole("link", { name: `目标报告 ${a}` })).toBeInTheDocument();
  });
  it("same-user credential refresh reauthorizes a denied activity without losing the target", async () => {
    vi.mocked(api.getTaskActivity).mockRejectedValueOnce({ response: { status: 401 } }).mockResolvedValue(page);
    render(<Harness />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Agent 任务" })).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "选择 A" }));
    await waitFor(() => expect(screen.getByText("任务访问已失效")).toBeInTheDocument());
    expect(screen.queryByRole("link", { name: `目标报告 ${a}` })).toBeNull();
    act(() => {
      localStorage.setItem("access_token", "new-jwt");
      useAuthStore.setState({ token: "new-jwt" });
    });
    await waitFor(() => expect(screen.getByRole("link", { name: `目标报告 ${a}` })).toBeInTheDocument());
    expect(api.getTaskAvailability).toHaveBeenCalledTimes(1);
  });
  it("same-window tenant change is detected by bounded identity polling", async () => {
    render(<Harness />);
    await select();
    localStorage.setItem("tenant_slug", "other");
    await waitFor(() => expect(screen.queryByRole("link", { name: `目标报告 ${a}` })).toBeNull());
  });
  it("logout clears body and selection immediately", async () => {
    render(<Harness />);
    await select();
    act(() => useAuthStore.getState().logout());
    expect(screen.queryByRole("link", { name: `目标报告 ${a}` })).toBeNull();
    expect(screen.queryByRole("button", { name: "Agent 任务" })).toBeNull();
  });
  it("tenant storage change clears selected task before presenting old content", async () => {
    render(<Harness />);
    await select();
    act(() => {
      localStorage.setItem("tenant_slug", "other");
      window.dispatchEvent(new Event("storage"));
    });
    expect(screen.queryByRole("link", { name: `目标报告 ${a}` })).toBeNull();
  });
  it("skips disabled task probes, rechecks enablement and drops the selection when disabled again", async () => {
    const setRuntime = (enabled: boolean) => useAuthStore.setState(state => ({
      user: { ...state.user!, agent_task_runtime_enabled: enabled },
    }));
    setRuntime(false);
    render(<Harness />);
    expect(api.getTaskAvailability).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Agent 任务" })).toBeNull();
    act(() => setRuntime(true));
    await select();
    expect(api.getTaskAvailability).toHaveBeenCalledTimes(1);
    act(() => setRuntime(false));
    expect(screen.getByText("选中任务 无")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Agent 任务" })).toBeNull();
    expect(api.getTaskAvailability).toHaveBeenCalledTimes(1);
  });
  it("404 availability hides task entry", async () => {
    vi.mocked(api.getTaskAvailability).mockRejectedValue({ response: { status: 404 } });
    render(<Harness />);
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.queryByRole("button", { name: "Agent 任务" })).toBeNull();
  });
  it("empty directory disables creation with explanation and no secret fields", async () => {
    vi.mocked(api.listTaskInstallations).mockResolvedValue({ items: [] });
    render(<Harness />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Agent 任务" })).toBeInTheDocument());
    await beginCreate();
    await waitFor(() => expect(screen.getByText("暂无适用于本报告的插件安装，无法创建任务。")).toBeInTheDocument());
    expect(screen.getByRole("button", { name: "创建任务" })).toBeDisabled();
    expect(screen.queryByLabelText(/secret|密钥/i)).toBeNull();
  });
  it("clears creation on report navigation and unmount without losing the selected task", async () => {
    const view = render(<Harness />);
    await select();
    expect(api.listTaskInstallations).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("追加指令"), { target: { value: "当前任务指令" } });
    await beginCreate();
    fireEvent.change(await screen.findByLabelText("初始指令"), { target: { value: "甲的资料" } });
    view.rerender(<Harness report={b} />);
    expect(screen.queryByRole("region", { name: "创建任务" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: `目标报告 ${a}` })).toBeInTheDocument();
    expect(api.listTaskInstallations).toHaveBeenCalledTimes(1);
    await beginCreate();
    expect(screen.getByText(`创建目标报告 ${b}`)).toBeVisible();
    expect(screen.getByLabelText("初始指令")).toHaveValue("");
    expect(api.listTaskInstallations).toHaveBeenLastCalledWith(b, expect.any(AbortSignal));
    view.rerender(<Harness report={null} />);
    expect(screen.queryByRole("button", { name: "以本报告创建任务" })).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "创建任务" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: `目标报告 ${a}` })).toBeInTheDocument();
    expect(screen.getByLabelText("追加指令")).toHaveValue("当前任务指令");
    expect(api.createTask).not.toHaveBeenCalled();
  });
  it("ignores a late creation response after leaving its report", async () => {
    let finish!: () => void;
    vi.mocked(api.createTask).mockImplementationOnce(() => new Promise(resolve => {
      finish = () => resolve({ ...task, task_id: b });
    }));
    const view = render(<Harness />);
    await select();
    await beginCreate();
    await waitFor(() => expect(screen.getByLabelText("初始指令")).toBeEnabled());
    fireEvent.change(screen.getByLabelText("初始指令"), { target: { value: "读取报告" } });
    fireEvent.click(screen.getByRole("button", { name: "创建任务" }));
    const signal = vi.mocked(api.createTask).mock.calls[0][1]!;
    view.rerender(<Harness report={b} />);
    expect(signal.aborted).toBe(true);
    await act(async () => finish());
    expect(screen.getByLabelText("选择任务")).toHaveValue(a);
    expect(screen.getByRole("button", { name: "以本报告创建任务" })).toBeEnabled();
  });
  it("drops an unconfirmed creation when credentials refresh", async () => {
    render(<Harness />);
    await beginCreate();
    fireEvent.change(await screen.findByLabelText("初始指令"), { target: { value: "甲的资料" } });
    act(() => {
      localStorage.setItem("access_token", "new-jwt");
      useAuthStore.setState({ token: "new-jwt" });
    });
    expect(screen.queryByRole("region", { name: "创建任务" })).not.toBeInTheDocument();
    expect(api.listTaskInstallations).toHaveBeenCalledTimes(1);
    expect(api.createTask).not.toHaveBeenCalled();
  });
  it("creates with exact immutable explicit report body", async () => {
    vi.mocked(api.createTask).mockResolvedValue(task);
    render(<Harness />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Agent 任务" })).toBeInTheDocument());
    await beginCreate();
    await waitFor(() => expect(screen.getByLabelText("初始指令")).toBeEnabled());
    fireEvent.change(screen.getByLabelText("初始指令"), { target: { value: "读取事实" } });
    fireEvent.click(screen.getByRole("button", { name: "创建任务" }));
    await waitFor(() => expect(api.createTask).toHaveBeenCalled());
    expect(api.createTask).toHaveBeenCalledWith({
      report_id: a,
      installation_id: a,
      request_key: expect.any(String),
      initial_text: "读取事实"
    }, expect.any(AbortSignal));
  });
  it("unconfirmed append retries same original body/key despite input changes; duplicate clicks prevented", async () => {
    let reject!: (e: unknown) => void;
    vi.mocked(api.appendTaskMessage).mockReturnValueOnce(new Promise((_, r) => {
      reject = r;
    })).mockResolvedValueOnce({ message_id: b, sequence: 1, state: "accepted" });
    render(<Harness />);
    await select();
    fireEvent.change(screen.getByLabelText("追加指令"), { target: { value: "原始指令" } });
    fireEvent.click(screen.getByRole("button", { name: "发送指令" }));
    fireEvent.click(screen.getByRole("button", { name: "发送指令" }));
    expect(api.appendTaskMessage).toHaveBeenCalledTimes(1);
    await act(async () => reject(new Error("lost response")));
    fireEvent.click(screen.getByRole("button", { name: "重试发送原指令" }));
    await waitFor(() => expect(api.appendTaskMessage).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.appendTaskMessage).mock.calls[0][1]).toEqual(vi.mocked(api.appendTaskMessage).mock.calls[1][1]);
    expect(screen.getByRole("status")).toHaveTextContent("指令已入队");
  });
  it("control lost response retry preserves epoch/action/key; 409 refreshes current state and new command uses fresh epoch", async () => {
    vi.mocked(api.controlTask).mockRejectedValueOnce(new Error("lost")).mockRejectedValueOnce({ response: { status: 409 } }).mockResolvedValueOnce({
      control_id: b,
      task_id: a,
      task_status: "paused",
      run_id: run,
      run_status: "paused",
      lease_epoch: 5
    });
    render(<Harness />);
    await select();
    fireEvent.click(screen.getByRole("button", { name: "暂停" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "重试原控制操作" })).toBeInTheDocument());
    vi.mocked(api.getTaskActivity).mockResolvedValue({ ...page, lease_epoch: 4 });
    fireEvent.click(screen.getByRole("button", { name: "重试原控制操作" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("状态已变化，已刷新"));
    expect(vi.mocked(api.controlTask).mock.calls[0][1]).toEqual(vi.mocked(api.controlTask).mock.calls[1][1]);
    await waitFor(() => expect(screen.getByText("运行轮次 4")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "暂停" }));
    await waitFor(() => expect(api.controlTask).toHaveBeenCalledTimes(3));
    expect(vi.mocked(api.controlTask).mock.calls[2][1].expected_epoch).toBe(4);
    expect(vi.mocked(api.controlTask).mock.calls[2][1].idempotency_key).not.toBe(vi.mocked(api.controlTask).mock.calls[0][1].idempotency_key);
  });
});

it("keeps Enter addressed to bound A after selecting B; only explicit new task uses B", async () => {
  const bound = {...task, model_deployment:{deployment_id:a,name:"模型甲",version:"1"}};
  vi.mocked(api.listTasks).mockResolvedValue({items:[bound],total:1,page:1,page_size:20});
  vi.mocked(api.listTaskInstallations).mockResolvedValue({items:[{installation_id:a,plugin_key:"openqms.controlled-d5-model",plugin_version:"1"}]});
  vi.mocked(api.appendTaskMessage).mockResolvedValue({message_id:b,sequence:1,state:"accepted"});
  vi.mocked(api.createTask).mockResolvedValue({...bound,task_id:b,model_deployment:{deployment_id:b,name:"模型乙",version:"2"}});
  render(<Harness />);
  await select();
  fireEvent.change(screen.getByLabelText("选择任务"),{target:{value:a}});
  await waitFor(() => expect(screen.getByText("当前接收方：模型甲 · 1")).toBeInTheDocument());
  await beginCreate();
  await waitFor(() => expect(screen.getByLabelText("新任务模型")).toBeEnabled());
  fireEvent.change(screen.getByLabelText("新任务模型"),{target:{value:b}});
  fireEvent.change(screen.getByLabelText("追加指令"),{target:{value:"继续甲"}});
  fireEvent.keyDown(screen.getByLabelText("追加指令"),{key:"Enter",code:"Enter"});
  await waitFor(() => expect(api.appendTaskMessage).toHaveBeenCalledWith(a,{content:"继续甲",idempotency_key:expect.any(String)},expect.any(AbortSignal)));
  fireEvent.change(screen.getByLabelText("初始指令"),{target:{value:"新任务乙"}});
  fireEvent.click(screen.getByRole("button",{name:"用 模型乙 · 2 开始新任务（自由对话）"}));
  await waitFor(() => expect(api.createTask).toHaveBeenCalledWith(expect.objectContaining({model_deployment_id:b,initial_text:"新任务乙"}),expect.any(AbortSignal)));
});
it("polls model questions and accepts supplement while launch is pending",async()=>{
  vi.mocked(api.getTaskActivity).mockResolvedValue({...page,run_status:"pending"});
  vi.mocked(api.listTasks).mockResolvedValue({items:[{...task,model_deployment:{deployment_id:a,name:"模型甲",version:"1"}}],total:1,page:1,page_size:20});
  vi.mocked(api.launchTask).mockReturnValue(new Promise(()=>{}));
  render(<Harness />); await select();
  fireEvent.change(screen.getByLabelText("选择任务"),{target:{value:a}});
  fireEvent.click(await screen.findByRole("button",{name:"启动模型任务"}));
  await waitFor(()=>expect(api.launchTask).toHaveBeenCalledTimes(1));
  expect(await screen.findByText("请补充")).toBeInTheDocument();
  expect(screen.getByLabelText("追加指令")).toBeEnabled();
});
it('sends correction only as explicit source-free intent for a current-task pending proposal',async()=>{
  vi.mocked(api.listTasks).mockResolvedValue({items:[{...task,model_deployment:{deployment_id:a,name:'模型甲',version:'1'}}],total:1,page:1,page_size:20});
  render(<Harness />); await select();
  fireEvent.change(screen.getByLabelText('选择任务'),{target:{value:a}});
  fireEvent.change(await screen.findByLabelText('更正当前任务建议'),{target:{value:b}});
  fireEvent.click(screen.getByRole('button',{name:'明确更正选中建议'}));
  await waitFor(()=>expect(api.appendTaskMessage).toHaveBeenCalledWith(a,{content:JSON.stringify({intent:'replace_d5',predecessor_id:b}),idempotency_key:expect.any(String)},expect.any(AbortSignal)));
});
it('discards late model options after changing the creation report',async()=>{
  let resolve!: (v:any)=>void;
  vi.mocked(api.listModelDeployments).mockReturnValueOnce(new Promise(r=>{resolve=r})).mockResolvedValue({items:[]});
  vi.mocked(api.listTaskInstallations).mockResolvedValue({items:[{installation_id:a,plugin_key:'openqms.controlled-d5-model',plugin_version:'1'}]});
  const view=render(<Harness />);
  await waitFor(()=>expect(screen.getByRole('button',{name:'Agent 任务'})).toBeInTheDocument());
  await beginCreate();
  await waitFor(()=>expect(api.listModelDeployments).toHaveBeenCalledTimes(1));
  view.rerender(<Harness report={b}/>);
  await beginCreate();
  await act(async()=>resolve({items:[{deployment_id:a,name:'迟到旧模型',version:'1',kind:'local'}]}));
  expect(screen.queryByText(/迟到旧模型/)).toBeNull();
  expect(screen.getByRole('button',{name:'用 所选模型 开始新任务（自由对话）'})).toBeDisabled();
});
it.each([
  {status:'waiting',question:'受限旧问题',checkpoint_id:null,delivery:{kind:'needs_input'}},
  {status:'completed',question:null,checkpoint_id:null,delivery:{kind:'answer',message:'<em>受限旧回答</em>'}},
] as const)('clears restricted $status content on workflow denial without switching recipients',async workflow=>{
  const text = workflow.question ?? workflow.delivery.message;
  vi.mocked(api.listTasks).mockResolvedValue({items:[{...task,model_deployment:{deployment_id:a,name:'模型甲',version:'1'}}],total:1,page:1,page_size:20});
  vi.mocked(api.getTaskWorkflow).mockResolvedValueOnce(workflow).mockRejectedValue({response:{status:403}});
  render(<Harness />);await select();
  fireEvent.change(screen.getByLabelText('选择任务'),{target:{value:a}});
  await screen.findByText(text);
  await waitFor(()=>expect(screen.queryByText(text)).toBeNull(),{timeout:2500});
  expect(screen.getByText('当前接收方：模型甲 · 1')).toBeInTheDocument();
  expect(api.launchTask).not.toHaveBeenCalled();
});
it('explicit source-free start uses selected approved model without rewriting free initial text',async()=>{
  vi.mocked(api.listTaskInstallations).mockResolvedValue({items:[{installation_id:a,plugin_key:'openqms.controlled-d5-model',plugin_version:'1'}]});
  vi.mocked(api.createTask).mockReturnValue(new Promise(()=>{}));
  render(<Harness />);
  await waitFor(()=>expect(screen.getByRole('button',{name:'Agent 任务'})).toBeInTheDocument());
  await beginCreate();
  fireEvent.change(await screen.findByLabelText('新任务模型'),{target:{value:b}});
  fireEvent.change(screen.getByLabelText('初始指令'),{target:{value:'保留自由输入'}});
  fireEvent.click(screen.getByRole('button',{name:'用 模型乙 · 2 开始新任务（仅根据当前根因）'}));
  await waitFor(()=>expect(api.createTask).toHaveBeenCalledWith({report_id:a,installation_id:a,model_deployment_id:b,request_key:expect.any(String),initial_text:'deliver_d4_root_cause_candidate_v1'},expect.any(AbortSignal)));
  expect(screen.getByLabelText('初始指令')).toHaveValue('保留自由输入');
});
it('does not offer another launch while the current server run is active',async()=>{
  vi.mocked(api.listTasks).mockResolvedValue({items:[{...task,model_deployment:{deployment_id:a,name:'模型甲',version:'1'}}],total:1,page:1,page_size:20});
  render(<Harness />);await select();
  fireEvent.change(screen.getByLabelText('选择任务'),{target:{value:a}});
  expect(await screen.findByRole('button',{name:'启动模型任务'})).toBeDisabled();
});

it('names the bound recipient on the normal send action',async()=>{
  vi.mocked(api.listTasks).mockResolvedValue({items:[{...task,model_deployment:{deployment_id:a,name:'模型甲',version:'1'}}],total:1,page:1,page_size:20});
  render(<Harness/>);await select();
  fireEvent.change(screen.getByLabelText('选择任务'),{target:{value:a}});
  expect(await screen.findByRole('button',{name:'补充给 模型甲'})).toBeInTheDocument();
});
it('allows explicitly choosing an earlier checkpoint instead of silently using latest workflow checkpoint',async()=>{
  vi.mocked(api.listTasks).mockResolvedValue({items:[{...task,model_deployment:{deployment_id:a,name:'模型甲',version:'1'}}],total:1,page:1,page_size:20});
  vi.mocked(api.listTaskD5Checkpoints).mockResolvedValue({items:[{checkpoint_id:b,run_id:run,created_at:task.created_at}],total:1,page:1,page_size:20});
  vi.mocked(api.getTaskWorkflow).mockResolvedValue({status:'waiting',question:'当前问题',checkpoint_id:run});
  render(<Harness/>);await select();
  fireEvent.change(screen.getByLabelText('选择任务'),{target:{value:a}});
  fireEvent.change(await screen.findByLabelText('选择处理范围检查点'),{target:{value:b}});
  await waitFor(()=>expect(proposals.checkpointProposals).toHaveBeenCalledWith(a,b,expect.any(AbortSignal)));
  expect(screen.getByLabelText('选择处理范围检查点')).toHaveValue(b);
});

it('pages current-task pending correction choices rather than being trapped by the first report page',async()=>{
  vi.mocked(api.listTasks).mockResolvedValue({items:[{...task,model_deployment:{deployment_id:a,name:'模型甲',version:'1'}}],total:1,page:1,page_size:20});
  const current=(id:string)=>({proposal_id:id,task_id:a,original_text:'current',state:'pending' as const,basis_current:true,can_adopt:true,can_withdraw:true,created_at:task.created_at});
  vi.mocked(proposals.listD5Proposals).mockResolvedValue({items:Array.from({length:20},(_,i)=>({...current(`old-${i}`),task_id:'other-task'})),total:41,page:1,page_size:20});
  vi.mocked(proposals.listTaskD5Proposals).mockImplementation(async(_report,_task,page)=>({items:page===2?[current(b)]:Array.from({length:20},(_,i)=>current(`current-${i}`)),total:21,page:page??1,page_size:20}));
  render(<Harness/>);await select();
  fireEvent.change(screen.getByLabelText('选择任务'),{target:{value:a}});
  fireEvent.click(await screen.findByRole('button',{name:'下一页待更正建议'}));
  await waitFor(()=>expect(proposals.listTaskD5Proposals).toHaveBeenLastCalledWith(a,a,2,expect.any(AbortSignal)));
  fireEvent.change(screen.getByLabelText('更正当前任务建议'),{target:{value:b}});
  fireEvent.click(screen.getByRole('button',{name:'明确更正选中建议'}));
  await waitFor(()=>expect(api.appendTaskMessage).toHaveBeenCalledWith(a,{content:JSON.stringify({intent:'replace_d5',predecessor_id:b}),idempotency_key:expect.any(String)},expect.any(AbortSignal)));
});

it('separates D4 analysis creation using only server-approved D4 profile and fixed source-neutral intent',async()=>{
 vi.mocked(api.listTaskInstallations).mockResolvedValue({items:[
   {installation_id:b,plugin_key:'openqms.controlled-d5-model',plugin_version:'d5'},
   {installation_id:a,plugin_key:'openqms.controlled-d5-model',plugin_version:'d4'},
 ]});
 vi.mocked(api.listModelDeployments).mockResolvedValue({items:[
   {deployment_id:a,name:'D5措施模型',version:'1',kind:'cloud',profile:'model_d5_proposal_r6_v1',installation_id:b},
   {deployment_id:b,name:'D4候选模型',version:'1',kind:'cloud',profile:'model_d4_candidate_v1',installation_id:a},
 ]});
 vi.mocked(api.createTask).mockReturnValue(new Promise(()=>{}));
 render(<Harness/>);await screen.findByRole('button',{name:'Agent 任务'});await beginCreate();
 fireEvent.change(await screen.findByLabelText('新任务类型'),{target:{value:'d4'}});
 await waitFor(() => expect(screen.getByLabelText('新任务模型')).toHaveValue(b));
 fireEvent.change(await screen.findByLabelText('D4 输入 FMEA'),{target:{value:a}});
 fireEvent.change(await screen.findByLabelText('D4 输入原因节点'),{target:{value:'cause-A'}});
 fireEvent.click(screen.getByRole('button',{name:'开始 D4 根因分析候选任务'}));
 // capa_d4_candidates.START_MESSAGE is the server's fixed D4 wire contract.
 await waitFor(()=>expect(api.createTask).toHaveBeenCalledWith({report_id:a,installation_id:a,model_deployment_id:b,request_key:expect.any(String),initial_text:'analyze_d4_candidate_v1',derived_source_scope:{target_report_id:a,fmea_id:a,cause_node_id:'cause-A'}},expect.any(AbortSignal)));
 expect(screen.getByText(/新增事实请先维护 D2\/D3\/FMEA/)).toBeInTheDocument();
});

it('offers only complete-source R6 D5 deployments for new D5 tasks',async()=>{
 vi.mocked(api.listTaskInstallations).mockResolvedValue({items:[{installation_id:a,plugin_key:'openqms.controlled-d5-model',plugin_version:'1'}]});
 vi.mocked(api.listModelDeployments).mockResolvedValue({items:[{deployment_id:a,name:'旧版部署',version:'1',kind:'cloud',profile:'model_d5_proposal_v1'},{deployment_id:b,name:'完整来源部署',version:'2',kind:'cloud',profile:'model_d5_proposal_r6_v1'}]});
 render(<Harness/>);await screen.findByRole('button',{name:'Agent 任务'});await beginCreate();
 const picker=await screen.findByLabelText('新任务模型');
 await waitFor(()=>expect(picker).toHaveTextContent('完整来源部署'));
 expect(picker).not.toHaveTextContent('旧版部署');
});

it('never paints a late FMEA cause from a previous creation report',async()=>{
 const fmea=await import('../../api/fmea');let resolve!:(v:any)=>void;
 vi.mocked(fmea.getFMEA).mockReturnValueOnce(new Promise(r=>resolve=r));
 vi.mocked(api.listTaskInstallations).mockResolvedValue({items:[{installation_id:a,plugin_key:'openqms.controlled-d5-model',plugin_version:'1'}]});
 const view=render(<Harness/>);await screen.findByRole('button',{name:'Agent 任务'});await beginCreate();
 fireEvent.change(await screen.findByLabelText('新任务类型'),{target:{value:'d4'}});
 fireEvent.change(await screen.findByLabelText('D4 输入 FMEA'),{target:{value:a}});
 await waitFor(()=>expect(fmea.getFMEA).toHaveBeenCalled());
 view.rerender(<Harness report={b}/>);await beginCreate();
 await act(async()=>resolve({graph_data:{nodes:[{id:'old-cause',type:'FailureCause',name:'旧报告受限原因'}]}}));
 expect(screen.queryByText('旧报告受限原因')).toBeNull();
 expect(screen.getByLabelText('D4 输入原因节点')).toHaveValue('');
});

describe("workbench investigation", () => {
  const row = {
    task_kind: "agent_investigation", task_id: b, source_id: a, source_record_no: "8D-42",
    record_url: "/capa/" + a, title: "调查 · 密封圈泄漏", owner_name: "林妍", factory_name: "苏州",
    product_line_code: "PV", relationship: "assigned", status: "ready", updated_at: task.updated_at,
    next_action: "核对调查依据", related_records: [{ module: "fmea" as const, number: "PF-42", url: "/fmea/" + run, version: 5 }],
  } as const;

  function Workbench({ onDenied = vi.fn() }) {
    return <MemoryRouter><AgentTaskProvider>
      <AgentSidebar />
      <StartInvestigation productLine="PV" />
      <InvestigationRow task={{ ...row, related_records: [...row.related_records] }} onDenied={onDenied} />
    </AgentTaskProvider></MemoryRouter>;
  }

  it("gates bookmarked shares and clears the result immediately when tasks are disabled", async () => {
    const runtime = (enabled: boolean) => useAuthStore.setState(state => ({
      user: { ...state.user!, agent_task_runtime_enabled: enabled },
    }));
    runtime(false);
    vi.mocked(api.getSharedResult).mockResolvedValueOnce({
      result_id: b, task_id: a, run_id: run, data_class: "restricted",
      payload: { explanations: ["已授权分析"], support: [], opposition: [], missing_information: [], conditional_recommendations: [] },
      sources: [{ receipt_id: b, source_capa_id: a, projection_id: "capa.d4.summary.masked.v1",
        projection_digest: "5".repeat(64), data_class: "internal" }],
    });
    render(<MemoryRouter initialEntries={["/agent/shared-results/" + b]}>
      <AgentTaskProvider><Routes>
        <Route path="/agent/shared-results/:shareId" element={<AgentSharedResultPage />} />
      </Routes></AgentTaskProvider>
    </MemoryRouter>);
    expect(api.getSharedResult).not.toHaveBeenCalled();
    act(() => runtime(true));
    await screen.findByText("已授权分析");
    const [id, signal] = vi.mocked(api.getSharedResult).mock.calls[0];
    expect(id).toBe(b);
    act(() => runtime(false));
    expect(signal.aborted).toBe(true);
    expect(screen.queryByText("已授权分析")).toBeNull();
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("starts only after selection and discards the workbench target on closing", async () => {
    vi.mocked(listCAPAs).mockResolvedValue({
      items: [{ report_id: b, document_no: "8D-42", title: "密封圈泄漏" } as any], page: 1, total: 1, page_size: 8,
    });
    render(<Workbench />);
    await screen.findByRole("button", { name: "Agent 任务" });
    fireEvent.click(screen.getByRole("button", { name: "Start investigation" }));
    fireEvent.click(await screen.findByRole("button", { name: /8D-42 · 密封圈泄漏/ }));
    await screen.findByText("创建目标报告 " + b);
    expect(api.listTaskInstallations).toHaveBeenCalledWith(b, expect.any(AbortSignal));
    expect(api.createTask).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText("关闭任务侧栏"));
    await waitFor(() => expect(screen.queryByText("创建目标报告 " + b)).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "Agent 任务" }));
    expect(screen.queryByText("以本报告创建任务")).toBeNull();
  });

  it("restores the exact task outside the directory page, with only its own receipt", async () => {
    vi.mocked(api.getTask).mockResolvedValueOnce({ ...task, task_id: b });
    vi.mocked(api.getTaskActivity).mockResolvedValue({ ...page, task_id: b, window_end_sequence: 1, items: [{
      kind: "event", sequence: 1, created_at: task.created_at, data: {
        event_id: run, task_id: b, run_id: run, event_type: "query_completed", data_class: "restricted",
        payload: { stage: null, message: null, completed: null, total: null },
        sources: [{ receipt_id: run, source_capa_id: a, projection_id: "iqc.read_inspection", source_object_id: b,
          projection_digest: "f".repeat(64), data_class: "internal" }],
      },
    }] });
    render(<Workbench />);
    await screen.findByRole("button", { name: "Agent 任务" });
    expect(screen.getByRole("link", { name: "PF-42 · v5" })).toHaveAttribute("href", "/fmea/" + run);
    fireEvent.click(screen.getByRole("button", { name: "Evidence" }));
    await waitFor(() => expect(screen.getByText("读取凭据 " + run)).toBeVisible());
    expect(screen.getByLabelText("选择任务")).toHaveValue(b);
    expect(screen.getByText("打开当前单据")).toHaveAttribute("href", "/iqc/inspections/" + b);
    expect(api.getTask).toHaveBeenCalledWith(b, expect.any(AbortSignal));
    act(() => useAuthStore.setState(state => ({ user: { ...state.user!, permissions: { capa: 0 } } })));
    expect(screen.queryByText("读取凭据 " + run)).toBeNull();
    expect(screen.queryByLabelText("选择任务")).toBeNull();
  });

  it("ignores an earlier row while the last clicked investigation is still authorizing", async () => {
    let first!: (value: typeof task) => void;
    let second!: (value: typeof task) => void;
    vi.mocked(api.getTask)
      .mockReturnValueOnce(new Promise(resolve => { first = resolve; }))
      .mockReturnValueOnce(new Promise(resolve => { second = resolve; }));
    render(<MemoryRouter><AgentTaskProvider>
      <AgentSidebar />
      {[a, b].map(id => <InvestigationRow key={id}
        task={{ ...row, task_id: id, related_records: [] }} onDenied={vi.fn()} />)}
    </AgentTaskProvider></MemoryRouter>);
    await screen.findByRole("button", { name: "Agent 任务" });
    const buttons = screen.getAllByRole("button", { name: "Continue" });
    fireEvent.click(buttons[0]);
    fireEvent.click(buttons[1]);
    await act(async () => first(task));
    expect(screen.queryByRole("dialog")).toBeNull();
    vi.mocked(api.getTaskActivity).mockResolvedValue({ ...page, task_id: b });
    await act(async () => second({ ...task, task_id: b }));
    expect(await screen.findByLabelText("选择任务")).toHaveValue(b);
    expect(api.getTaskActivity).toHaveBeenCalledTimes(1);
  });

  it("clears the selected investigation and its controls on activity revocation", async () => {
    vi.mocked(api.getTaskActivity).mockRejectedValueOnce({ response: { status: 403 } });
    vi.mocked(api.listTasks).mockResolvedValue({ items: [], total: 0, page: 1, page_size: 20 });
    render(<Harness />);
    await screen.findByRole("button", { name: "Agent 任务" });
    fireEvent.click(screen.getByText("选择 A"));
    await screen.findByText("任务访问已失效");
    expect(screen.getByText("选中任务 无")).toBeVisible();
    expect(screen.getByLabelText("选择任务")).toHaveValue("");
    expect(screen.queryByLabelText("追加指令")).toBeNull();
  });

  it("rejects another task on the same report, and handles a withdrawn target", async () => {
    const denied = vi.fn();
    vi.mocked(api.getTask).mockResolvedValueOnce(task).mockRejectedValueOnce({ response: { status: 403 } });
    render(<Workbench onDenied={denied} />);
    await screen.findByRole("button", { name: "Agent 任务" });
    for (const count of [1, 2]) {
      const resume = screen.getByRole("button", { name: "Continue" });
      await waitFor(() => expect(resume).toBeEnabled());
      fireEvent.click(resume);
      await waitFor(() => expect(denied).toHaveBeenCalledTimes(count));
    }
    expect(api.getTaskActivity).not.toHaveBeenCalled();
  });
});
