import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, expect, it, vi } from 'vitest';
import * as api from '../../api/agentTasks';
import { expectAssistantHandoff } from '../../test-support/assistantHandoffGate';
import type { PFMEARevisionDraft, RuntimeResult } from '../../types/agentTask';
import AgentPFMEADrafts from './AgentPFMEADrafts';

vi.mock('../../api/agentTasks', () => ({ listPFMEARevisionDrafts: vi.fn(), requestPFMEARevisionDraft: vi.fn(), decidePFMEARevisionDraft: vi.fn() }));
vi.mock('../../hooks/usePermission', () => ({ usePermission: () => ({ canEdit: () => true }) }));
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
