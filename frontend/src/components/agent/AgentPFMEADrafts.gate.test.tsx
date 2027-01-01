import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, expect, it, vi } from 'vitest';
import * as api from '../../api/agentTasks';
import { expectAssistantHandoff } from '../../test-support/assistantHandoffGate';
import type { PFMEARevisionDraft, RuntimeResult } from '../../types/agentTask';
import AgentPFMEADrafts from './AgentPFMEADrafts';

vi.mock('../../api/agentTasks', () => ({
  getPFMEAControls: vi.fn(), previewPFMEAControl: vi.fn(), savePFMEAControl: vi.fn(),
  listPFMEARevisionDrafts: vi.fn(), requestPFMEARevisionDraft: vi.fn(), decidePFMEARevisionDraft: vi.fn() }));
vi.mock('../../hooks/usePermission', () => ({ usePermission: () => ({ canEdit: () => true, canView: () => true }) }));
vi.mock('./useAgentTaskActivity', () => ({ readAgentIdentity: () => 'actor', readAgentCredential: () => 'credential' }));

const result: RuntimeResult = {
  result_id: 'result', task_id: 'task', run_id: 'run', data_class: 'restricted',
  payload: { explanations: [], support: [], opposition: [], missing_information: [], conditional_recommendations: [] },
  sources: [{ receipt_id: 'receipt', source_capa_id: 'report', projection_digest: 'evidence', data_class: 'internal',
    projection_id: 'fmea.read_failure_chain', source_object_id: 'pfmea' }],
};
const pending: PFMEARevisionDraft = {
  draft_id: 'draft', task_id: 'task', result_id: 'result', fmea_id: 'pfmea', status: 'pending',
  approval_mode: 'manual',
  source_version: 5, source_lock_version: 8, source_digest: 'evidence', old_title: '原批准标题',
  proposed_title: '员工核对后的标题', created_at: '2026-01-01T00:00:00Z',
};

beforeEach(() => vi.resetAllMocks());

it.each(['save', 'cancel'] as const)('PFMEA handoff %s keeps approved material unchanged', async decision => {
  const original = { title: pending.old_title, version: 5, stage: 'approved', revisionDraftTitle: null as string | null };
  let record = original;
  let drafts: PFMEARevisionDraft[] = [];
  vi.mocked(api.listPFMEARevisionDrafts).mockImplementation(async () => drafts);
  vi.mocked(api.requestPFMEARevisionDraft).mockImplementation(async () => { drafts = [pending]; return pending; });
  vi.mocked(api.decidePFMEARevisionDraft).mockImplementation(async () => {
    const draft = { ...pending, status: decision === 'save' ? 'draft' : 'cancelled' } as const;
    drafts = [draft];
    if (decision === 'save') record = { ...record, revisionDraftTitle: pending.proposed_title };
    return draft;
  });
  render(<MemoryRouter><AgentPFMEADrafts result={result} identity="actor" credential="credential" /></MemoryRouter>);
  await expectAssistantHandoff({
    snapshot: () => record,
    start: async () => {
      fireEvent.click(screen.getByRole('button', { name: 'PFMEA 标题修订草稿' }));
      fireEvent.change(screen.getByLabelText('拟改标题'), { target: { value: pending.proposed_title } });
      fireEvent.click(await screen.findByRole('button', { name: '申请 PFMEA 草稿' }));
    },
    review: async () => {
      await screen.findByText(`原标题 ${pending.old_title}`);
      await screen.findByText(`依据摘要 ${pending.source_digest}`);
      expect(api.decidePFMEARevisionDraft).not.toHaveBeenCalled();
    },
    decide: () => { fireEvent.click(screen.getByRole('button', { name: decision === 'save' ? '批准保存 PFMEA 草稿' : '取消 PFMEA 申请' })); },
    decisionVisible: async () => { await screen.findByText(decision === 'save' ? '已保存修订草稿' : '已取消'); },
    afterDecision: { ...original, revisionDraftTitle: decision === 'save' ? pending.proposed_title : null },
  });
  expect(api.requestPFMEARevisionDraft).toHaveBeenCalledExactlyOnceWith('task', expect.objectContaining({
    result_id: 'result', fmea_id: 'pfmea', proposed_title: pending.proposed_title,
  }), expect.any(AbortSignal));
  expect(api.decidePFMEARevisionDraft).toHaveBeenCalledExactlyOnceWith('task', 'draft', decision, expect.any(AbortSignal));
});


const source = { task_id: "task", result_id: "result", fmea_id: "pfmea", version_id: "approved",
  document_no: "PF-42", version: "v5.0" };
const target = { step_id: "step-20", cause_id: "cause", control_id: "dc" };
const method = { ...target, name: "气密试验", kind: "DetectionControl", shared: true,
  step: "020 装配", mode: "泄漏", cause: "压伤", detection_step_id: "step-30", detection_step: "030 气密检查" } as const;
const proposal = { proposed: "增加气密复检", reason: "复核密封装配风险" };

async function openReview() {
  vi.mocked(api.getPFMEAControls).mockResolvedValue({ ...source, title: "装配", controls: [method], saved: null });
  vi.mocked(api.previewPFMEAControl).mockResolvedValue({
    ...source, ...target, ...proposal, control: method, evidence: ["IQC-18 · L1120"], expires_at: 2100000000,
    preview_token: "bound-review", impacts: [{ cp_id: "cp", document_no: "CP-42", version: 6,
      item_id: "row", step_id: "step-30", step_no: "030", characteristic_no: "SC-1", special_class: "SC",
      product_characteristic: "泄漏量", process_characteristic: null, control_method: "逐件", sample_frequency: "每批", reaction_plan: "隔离并复核" }],
  });
  const view = render(<MemoryRouter><AgentPFMEADrafts result={result} identity="actor" credential="credential" /></MemoryRouter>);
  fireEvent.click(screen.getByRole("button", { name: "PFMEA 控制措施修订" }));
  fireEvent.change(await screen.findByLabelText("工序"), { target: { value: "step-20" } });
  fireEvent.change(screen.getByLabelText("失效模式与原因"), { target: { value: "cause" } });
  fireEvent.change(screen.getByLabelText("现行控制"), { target: { value: "dc" } });
  fireEvent.change(screen.getByLabelText("拟改措施"), { target: { value: proposal.proposed } });
  fireEvent.change(screen.getByLabelText("修订原因"), { target: { value: proposal.reason } });
  fireEvent.click(screen.getByRole("button", { name: "预览差异与控制计划影响" }));
  expect(await screen.findByText("反应计划 · 隔离并复核")).toBeVisible();
  expect(screen.getByText("IQC-18 · L1120")).toBeVisible();
  expect(screen.getByText("气密试验")).toBeVisible();
  expect(screen.getByText("增加气密复检")).toBeVisible();
  expect(screen.getByText(/仅为选中原因创建副本/)).toBeVisible();
  expect(screen.getByRole("link", { name: "CP-42 v6" })).toHaveAttribute("href", "/control-plans/cp");
  expect(api.savePFMEAControl).not.toHaveBeenCalled();
  return view;
}

it("confirms the reviewed cause and control once, then links the working document", async () => {
  vi.mocked(api.savePFMEAControl).mockResolvedValue({ ...source, version_id: "new", version: "v5.1" });
  await openReview();
  const confirm = screen.getByRole("button", { name: "确认保存修订草稿" });
  fireEvent.click(confirm);
  fireEvent.click(confirm);
  expect(await screen.findByRole("link", { name: "打开 PFMEA 办理评审" })).toHaveAttribute("href", "/fmea/pfmea-wizard/pfmea");
  expect(api.savePFMEAControl).toHaveBeenCalledExactlyOnceWith("task", expect.objectContaining({ ...target, ...proposal }),
    expect.objectContaining({ preview_token: "bound-review" }), expect.any(AbortSignal));
});

it("clears the review and requires a new read after permission loss", async () => {
  vi.mocked(api.savePFMEAControl).mockRejectedValue({ response: { status: 403 } });
  await openReview();
  fireEvent.click(screen.getByRole("button", { name: "确认保存修订草稿" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("重新读取");
  expect(screen.queryByText(/隔离并复核|气密试验|L1120/)).toBeNull();
  expect(screen.queryByRole("button", { name: "确认保存修订草稿" })).toBeNull();
});

it("discards the previous preview when editing or switching results", async () => {
  const view = await openReview();
  fireEvent.click(screen.getByRole("button", { name: "返回修改" }));
  expect(screen.queryByRole("button", { name: "确认保存修订草稿" })).toBeNull();
  vi.mocked(api.getPFMEAControls).mockRejectedValue(new Error("unavailable"));
  view.rerender(<MemoryRouter><AgentPFMEADrafts result={{...result, result_id: "other"}} identity="actor" credential="credential" /></MemoryRouter>);
  await screen.findByRole("alert");
  expect(screen.queryByText(/气密试验|L1120/)).toBeNull();
  expect(api.savePFMEAControl).not.toHaveBeenCalled();
});
