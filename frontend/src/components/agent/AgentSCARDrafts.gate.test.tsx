import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, expect, it, vi } from 'vitest';
import * as api from '../../api/agentTasks';
import { expectAssistantHandoff } from '../../test-support/assistantHandoffGate';
import type { RuntimeResult, SCARDraft } from '../../types/agentTask';
import AgentSCARDrafts from './AgentSCARDrafts';

vi.mock('../../api/agentTasks', () => ({
  listSCARDrafts: vi.fn(), listSCARBatches: vi.fn(), previewSCARDraft: vi.fn(), requestSCARDraft: vi.fn(), decideSCARDraft: vi.fn(),
}));
vi.mock('../../hooks/usePermission', () => ({ usePermission: () => ({ canEdit: () => true }) }));
vi.mock('./useAgentTaskActivity', () => ({ readAgentIdentity: () => 'actor', readAgentCredential: () => 'credential' }));

const result: RuntimeResult = {
  result_id: 'result', task_id: 'task', run_id: 'run', data_class: 'restricted',
  payload: { explanations: [], support: [], opposition: [], missing_information: [], conditional_recommendations: [] },
  sources: [
    { receipt_id: 'r1', source_capa_id: 'report', projection_digest: 'supplier-evidence', data_class: 'internal',
      projection_id: 'supplier.read_quality', source_object_id: 'supplier' },
    { receipt_id: 'r2', source_capa_id: 'report', projection_digest: 'iqc-evidence', data_class: 'internal',
      projection_id: 'iqc.read_inspection', source_object_id: 'inspection' },
  ],
};
const pending: SCARDraft = {
  draft_id: 'draft', task_id: 'task', result_id: 'result', supplier_id: 'supplier', inspection_id: 'inspection',
  scar_id: null, status: 'pending', approval_mode: 'manual', part_no: 'P1', lot_no: 'L1', source_digest: 'iqc-evidence',
  description: '批次测量超差', requested_action: '复核量具并反馈', created_at: '2026-01-01T00:00:00Z',
};

const batch = {
  result_id: 'result', supplier_id: 'supplier', inspection_id: 'inspection',
  supplier_no: 'SUP-1', inspection_no: 'IQC-1', lot_no: 'L1',
};
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.listSCARBatches).mockResolvedValue([batch]);
});

it('prepares editable text for one receipt only and clears it on source change', async () => {
  const second = { ...result.sources[1], receipt_id: 'r3', source_object_id: 'other' };
  vi.mocked(api.listSCARBatches).mockResolvedValue([batch, { ...batch, inspection_id: 'other', inspection_no: 'IQC-2' }]);
  vi.mocked(api.listSCARDrafts).mockResolvedValue([]);
  vi.mocked(api.previewSCARDraft).mockResolvedValueOnce(pending).mockRejectedValueOnce({ response: { status: 403 } });
  render(<MemoryRouter><AgentSCARDrafts result={{ ...result, sources: [...result.sources, second] }}
    identity="actor" credential="credential" /></MemoryRouter>);
  fireEvent.click(screen.getByRole('button', { name: 'SCAR 草稿' }));
  const prepare = await screen.findByRole('button', { name: '按拒收记录起草' });
  expect(screen.getByRole('option', { name: 'IQC-1 · SUP-1 · L1' })).toBeInTheDocument();
  fireEvent.click(prepare);
  await screen.findByDisplayValue(pending.description);
  expect(api.previewSCARDraft).toHaveBeenCalledWith('task', {
    result_id: 'result', supplier_id: 'supplier', inspection_id: 'inspection',
  }, expect.any(AbortSignal));
  expect(screen.getByLabelText('要求措施')).toHaveValue(pending.requested_action);
  fireEvent.change(screen.getByLabelText('问题描述'), { target: { value: '补充复核记录' } });
  expect(prepare).toBeDisabled();
  fireEvent.change(screen.getByLabelText('来料检验'), { target: { value: 'other' } });
  expect(screen.getByLabelText('问题描述')).toHaveValue('');
  expect(screen.getByLabelText('要求措施')).toHaveValue('');
  fireEvent.click(prepare);
  expect(await screen.findByRole('alert')).toHaveTextContent('无法起草');
  expect(screen.queryByRole('button', { name: '申请 SCAR 草稿' })).not.toBeInTheDocument();
  expect(api.requestSCARDraft).not.toHaveBeenCalled();
  expect(api.decideSCARDraft).not.toHaveBeenCalled();
});

it('never moves edited text to a different inspection when the panel reopens', async () => {
  const other = { ...batch, inspection_id: 'other', inspection_no: 'IQC-2' };
  vi.mocked(api.listSCARBatches).mockResolvedValueOnce([batch, other]).mockResolvedValueOnce([other]);
  vi.mocked(api.listSCARDrafts).mockResolvedValue([]);
  render(<MemoryRouter><AgentSCARDrafts result={result} identity="actor" credential="credential" /></MemoryRouter>);
  const toggle = screen.getByRole('button', { name: 'SCAR 草稿' });
  fireEvent.click(toggle);
  fireEvent.change(await screen.findByLabelText('问题描述'), { target: { value: '第一批超差' } });
  fireEvent.click(toggle);
  fireEvent.click(toggle);
  expect(await screen.findByLabelText('来料检验')).toHaveValue('other');
  expect(screen.getByLabelText('问题描述')).toHaveValue('');
});

it.each(['save', 'revoked'] as const)('SCAR handoff %s never issues a supplier notice', async outcome => {
  const before = { scarId: null as string | null, stage: null as string | null, dispatches: 0 };
  let record = before;
  let drafts: SCARDraft[] = [];
  vi.mocked(api.listSCARDrafts).mockImplementation(async () => drafts);
  vi.mocked(api.requestSCARDraft).mockImplementation(async () => { drafts = [pending]; return pending; });
  vi.mocked(api.decideSCARDraft).mockImplementation(async () => {
    if (outcome === 'revoked') throw { response: { status: 403 } };
    const saved = { ...pending, status: 'saved', scar_id: 'scar' } as const;
    drafts = [saved];
    record = { scarId: 'scar', stage: 'draft', dispatches: 0 };
    return saved;
  });
  render(<MemoryRouter><AgentSCARDrafts result={result} identity="actor" credential="credential" /></MemoryRouter>);
  await expectAssistantHandoff({
    snapshot: () => record,
    start: async () => {
      fireEvent.click(screen.getByRole('button', { name: 'SCAR 草稿' }));
      fireEvent.change(await screen.findByLabelText('问题描述'), { target: { value: pending.description } });
      fireEvent.change(screen.getByLabelText('要求措施'), { target: { value: pending.requested_action } });
      await waitFor(() => expect(screen.getByRole('button', { name: '申请 SCAR 草稿' })).toBeEnabled());
      fireEvent.click(screen.getByRole('button', { name: '申请 SCAR 草稿' }));
    },
    review: async () => {
      await screen.findByText('料号 P1 · 批次 L1');
      await screen.findByText(pending.requested_action);
      expect(api.decideSCARDraft).not.toHaveBeenCalled();
    },
    decide: () => { fireEvent.click(screen.getByRole('button', { name: '确认保存 SCAR 草稿' })); },
    decisionVisible: async () => {
      if (outcome === 'save') expect(await screen.findByRole('link', { name: '查看已保存的 SCAR' })).toHaveAttribute('href', '/scars/scar');
      else { await screen.findByRole('alert'); expect(screen.queryByRole('link', { name: '查看已保存的 SCAR' })).not.toBeInTheDocument(); }
    },
    afterDecision: outcome === 'save' ? { scarId: 'scar', stage: 'draft', dispatches: 0 } : before,
  });
  expect(api.requestSCARDraft).toHaveBeenCalledExactlyOnceWith('task', expect.objectContaining({
    result_id: 'result', supplier_id: 'supplier', inspection_id: 'inspection', description: pending.description, requested_action: pending.requested_action,
  }), expect.any(AbortSignal));
  expect(api.decideSCARDraft).toHaveBeenCalledExactlyOnceWith('task', 'draft', 'save', expect.any(AbortSignal));
});
