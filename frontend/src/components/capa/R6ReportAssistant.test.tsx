import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import * as agent from '../../api/agentTasks';
import * as d4 from '../../api/capaR6';
import * as d5 from '../../api/d5Proposals';
import { getFMEA, listFMEAs } from '../../api/fmea';
import type { AgentTask, ModelProfile } from '../../types/agentTask';
import R6ReportAssistant from './R6ReportAssistant';

vi.mock('../../api/agentTasks', () => ({
  listTaskInstallations: vi.fn(), listModelDeployments: vi.fn(), createTask: vi.fn(), launchTask: vi.fn(),
  getTaskWorkflow: vi.fn(), appendTaskMessage: vi.fn(),
}));
vi.mock('../../api/fmea', () => ({ getFMEA: vi.fn(), listFMEAs: vi.fn() }));
vi.mock('../../api/capaR6', () => ({ listD4Candidates: vi.fn(), getD4Confirmation: vi.fn(), confirmD4: vi.fn() }));
vi.mock('../../api/d5Proposals', () => ({ listTaskD5Proposals: vi.fn(), adoptD5Proposal: vi.fn() }));

const common = { reportId: 'report', reportLabel: '8D-123', productLine: 'line' };
function modelTask(profile: ModelProfile): AgentTask {
  return {
    task_id: 'task', target_capa_id: 'report', preferred_installation_id: 'installation', factory_id: 'factory',
    model_deployment: { profile, deployment_id: 'model', name: '批准模型', version: '1' },
    status: 'ready', approval_mode: 'manual', created_at: '', updated_at: '',
  };
}
function configure(profile: ModelProfile) {
  const task = modelTask(profile);
  vi.mocked(agent.listModelDeployments).mockResolvedValue({ items: [{ ...task.model_deployment!, kind: 'local' }] });
  vi.mocked(agent.createTask).mockResolvedValue(task);
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(agent.listTaskInstallations).mockResolvedValue({ items: [
    { plugin_key: 'openqms.controlled-d5-model', plugin_version: '1', installation_id: 'installation' },
  ] });
  vi.mocked(agent.launchTask).mockResolvedValue({ task_id: 'task', status: 'executed' });
  vi.mocked(agent.getTaskWorkflow).mockResolvedValue({ status: 'completed', checkpoint_id: null, question: null });
});
afterEach(cleanup);

it('launches D4 using the linked cause and only writes the edited root after confirmation', async () => {
  configure('model_d4_candidate_v1');
  vi.mocked(listFMEAs).mockResolvedValue({ items: [], total: 0, page: 1, page_size: 20 });
  vi.mocked(getFMEA).mockResolvedValue({ graph_data: { nodes: [{ id: 'cause', type: 'FailureCause', name: '原因' }], edges: [] } } as unknown as Awaited<ReturnType<typeof getFMEA>>);
  vi.mocked(d4.listD4Candidates).mockResolvedValue({ page: 1, page_size: 20, items: [{
    candidate_id: 'candidate', state: 'pending', version: 'v1', material_version: 'm1', original_text: '候选根因',
    supporting: [], opposing: [], missing_information: [], can_confirm: true, can_withdraw: true,
  }] });
  vi.mocked(d4.getD4Confirmation).mockResolvedValue({ candidate_id: 'candidate', current_root_text: '', material_version: 'm1', candidate_version: 'v1', can_confirm: true });
  const onWritten = vi.fn();
  const onReview = vi.fn();
  render(<R6ReportAssistant {...common} step="d4" linkedFmea="fmea" linkedNode="cause" onReview={onReview} onWritten={onWritten} />);
  fireEvent.click(screen.getByRole('button', { name: 'AI 分析根因' }));
  const dialog = within(await screen.findByRole('dialog', { name: 'D4 · AI 分析根因' }));
  const editor = await dialog.findByLabelText('最终根因');
  expect(agent.createTask).toHaveBeenCalledTimes(1);
  expect(agent.createTask).toHaveBeenCalledWith(expect.objectContaining({
    report_id: 'report', initial_text: 'analyze_d4_candidate_v1', derived_source_scope: {
      target_report_id: 'report', fmea_id: 'fmea', cause_node_id: 'cause',
    },
  }), expect.any(AbortSignal));
  expect(agent.launchTask).toHaveBeenCalledWith('task', expect.any(AbortSignal));
  expect(d4.listD4Candidates).toHaveBeenCalledWith('report', 1, expect.any(AbortSignal), 'task');
  expect(d4.confirmD4).not.toHaveBeenCalled();
  fireEvent.change(editor, { target: { value: '修改后根因' } });
  fireEvent.click(dialog.getByRole('button', { name: '是，填入 D4' }));
  await dialog.findByText('已填入 D4。请在报告中录入根因验证。');
  expect(d4.confirmD4).toHaveBeenCalledWith('report', 'candidate', expect.objectContaining({
    expected_candidate_version: 'v1', expected_material_version: 'm1', final_text: '修改后根因',
  }), expect.any(AbortSignal));
  expect(onWritten).toHaveBeenCalledTimes(1);
  expect(onReview).not.toHaveBeenCalled();
  fireEvent.click(dialog.getByRole('button', { name: '返回报告审核' }));
  expect(onReview).toHaveBeenCalledTimes(1);
});

it('handles a D5 question without recreating the task and fills only the checked suggestions', async () => {
  configure('model_d5_proposal_r6_v1');
  vi.mocked(agent.listTaskInstallations).mockResolvedValue({ items: [
    { plugin_key: 'openqms.controlled-d5-model', plugin_version: 'd4', installation_id: 'd4-installation' },
    { plugin_key: 'openqms.controlled-d5-model', plugin_version: 'd5', installation_id: 'installation' },
  ] });
  const task = modelTask('model_d5_proposal_r6_v1');
  vi.mocked(agent.listModelDeployments).mockResolvedValue({ items: [
    { deployment_id: 'd4-model', profile: 'model_d4_candidate_v1', name: 'D4 模型',
      version: '1', kind: 'local', installation_id: 'd4-installation' },
    { ...task.model_deployment!, kind: 'local', installation_id: 'installation' },
  ] });
  vi.mocked(agent.getTaskWorkflow).mockResolvedValue({ status: 'waiting', checkpoint_id: 'checkpoint', question: '是否按已验证根因继续？' });
  vi.mocked(agent.appendTaskMessage).mockImplementation(async () => {
    vi.mocked(agent.getTaskWorkflow).mockResolvedValue({ status: 'completed', checkpoint_id: null, question: null });
    return { message_id: 'message', sequence: 2, state: 'accepted' };
  });
  vi.mocked(d5.listTaskD5Proposals).mockResolvedValue({ page: 1, page_size: 20, total: 2, items: ['a', 'b'].map(id => ({
    proposal_id: id, task_id: 'task', state: 'pending', original_text: `建议 ${id}`, basis_current: true,
    can_adopt: true, can_withdraw: true, created_at: '2026-01-01T00:00:00Z',
  })) });
  const user = userEvent.setup();
  const onWritten = vi.fn();
  render(<R6ReportAssistant {...common} step="d5" onWritten={onWritten} onReview={vi.fn()} />);
  await user.click(screen.getByRole('button', { name: 'AI 生成措施' }));
  const dialog = within(await screen.findByRole('dialog', { name: 'D5 · AI 生成措施' }));
  await dialog.findByText('是否按已验证根因继续？');
  expect(agent.createTask).toHaveBeenCalledWith(expect.objectContaining({
    installation_id: 'installation', model_deployment_id: 'model',
  }), expect.any(AbortSignal));
  expect(dialog.queryByText('选择获准的分析配置')).not.toBeInTheDocument();
  await user.click(dialog.getByRole('button', { name: '按现有资料继续' }));
  const first = await dialog.findByRole('checkbox', { name: '措施建议 1' }, { timeout: 3000 });
  expect(agent.launchTask).toHaveBeenCalledTimes(1);
  expect(agent.appendTaskMessage).toHaveBeenCalledWith('task', expect.objectContaining({
    content: JSON.stringify({ intent: 'continue_d5', additional_context: 'none' }),
  }), expect.any(AbortSignal));
  expect(d5.adoptD5Proposal).not.toHaveBeenCalled();
  const confirm = dialog.getByRole('button', { name: '是，填入 D5' });
  expect(confirm).toBeDisabled();
  await user.click(first);
  expect(first).toBeChecked();
  const editor = dialog.getByLabelText('措施建议 1正文');
  await user.clear(editor);
  await user.type(editor, '修改后措施');
  expect(confirm).toBeEnabled();
  await user.click(confirm);
  await dialog.findByText('已填入 D5。请在报告中审核已采纳的措施。');
  expect(onWritten).toHaveBeenCalledTimes(1);
  expect(d5.adoptD5Proposal).toHaveBeenCalledExactlyOnceWith('report', 'a', expect.objectContaining({ final_text: '修改后措施' }), expect.any(AbortSignal));
});
