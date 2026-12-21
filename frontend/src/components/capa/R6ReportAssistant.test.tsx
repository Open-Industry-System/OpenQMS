import { act, cleanup, fireEvent, render, screen, within, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import * as agent from '../../api/agentTasks';
import client from '../../api/client';
import * as d4 from '../../api/capaR6';
import * as d5 from '../../api/d5Proposals';
import { getFMEA, listFMEAs } from '../../api/fmea';
import type { AgentTask, ModelProfile } from '../../types/agentTask';
import { PageAssistantProvider } from '../agent/PageAssistant';
import R6ReportAssistant, { R6SuggestionHistory } from './R6ReportAssistant';

vi.mock('../../api/agentTasks', () => ({
  listTaskInstallations: vi.fn(), listModelDeployments: vi.fn(), createTask: vi.fn(), launchTask: vi.fn(),
  getTaskWorkflow: vi.fn(), appendTaskMessage: vi.fn(),
}));
vi.mock('../../api/fmea', () => ({ getFMEA: vi.fn(), listFMEAs: vi.fn() }));
vi.mock('../../api/client', () => ({ default: { get: vi.fn(), post: vi.fn() } }));
vi.mock('../../api/capaR6', async importOriginal => ({ ...await importOriginal<typeof d4>(), listD4Candidates: vi.fn(), getD4Confirmation: vi.fn(), confirmD4: vi.fn() }));
vi.mock('../../api/d5Proposals', () => ({ listTaskD5Proposals: vi.fn(), listD5Proposals: vi.fn(), adoptD5Proposal: vi.fn() }));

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

function configureD4() {
  configure('model_d4_candidate_v1');
  vi.mocked(listFMEAs).mockResolvedValue({ items: [], total: 0, page: 1, page_size: 20 });
  vi.mocked(getFMEA).mockResolvedValue({ graph_data: { nodes: [{ id: 'cause', type: 'FailureCause', name: '原因' }], edges: [] } } as unknown as Awaited<ReturnType<typeof getFMEA>>);
}

function mockPendingSuggestions() {
  vi.mocked(d4.listD4Candidates).mockImplementation(async (_report, _page, _signal, taskId) => ({
    page: 1, page_size: 20, items: [{
      candidate_id: taskId!, state: 'pending', version: '1', material_version: 'm1', original_text: '根因 ' + taskId,
      supporting: [], opposing: [], missing_information: [], can_confirm: false, can_withdraw: false,
    }],
  }));
  vi.mocked(d5.listTaskD5Proposals).mockImplementation(async (_report, taskId) => ({
    page: 1, page_size: 20, total: 1, items: [{
      proposal_id: taskId, task_id: taskId, original_text: '措施 ' + taskId, state: 'pending',
      basis_current: true, can_adopt: true, can_withdraw: true, created_at: '2026-12-12',
    }],
  }));
}

it.each(['d4', 'd5'] as const)('opens the current %s proposal automatically after long inference', async step => {
  if (step === 'd4') configureD4();
  else configure('model_d5_proposal_r6_v1');
  mockPendingSuggestions();
  let finish!: () => void;
  vi.mocked(agent.launchTask).mockImplementation(() => new Promise(resolve => {
    finish = () => resolve({ task_id: 'task', status: 'executed' });
  }));
  const poll = vi.mocked(agent.getTaskWorkflow);
  poll.mockResolvedValue({ status: 'running', checkpoint_id: null, question: null });
  const written = vi.fn();
  vi.useFakeTimers();
  try {
    render(<PageAssistantProvider pageKey="report"><R6ReportAssistant {...common} step={step} linkedFmea="fmea" linkedNode="cause" onWritten={written} /></PageAssistantProvider>);
    fireEvent.click(screen.getByRole('button', { name: step === 'd4' ? 'AI 分析根因' : 'AI 生成措施' }));
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(d4.listD4Candidates).not.toHaveBeenCalled();
    expect(d5.listTaskD5Proposals).not.toHaveBeenCalled();
    poll.mockResolvedValue({ status: 'completed', checkpoint_id: null, question: null, delivery: { kind: 'proposal' } });
    await act(async () => { finish(); });
    expect(screen.getByText(step === 'd4' ? '根因 task' : '措施 task')).toBeVisible();
    expect(screen.queryByRole('timer')).toBeNull();
    expect(agent.launchTask).toHaveBeenCalledOnce();
    expect(written).not.toHaveBeenCalled();
    expect(d4.confirmD4).not.toHaveBeenCalled();
    expect(d5.adoptD5Proposal).not.toHaveBeenCalled();
  } finally {
    vi.useRealTimers();
  }
});

it.each(['d4', 'd5'] as const)('keeps %s waiting through slow polls and automatically shows the authorized result', async step => {
  if (step === 'd4') configureD4();
  else configure('model_d5_proposal_r6_v1');
  vi.mocked(agent.launchTask).mockImplementation(() => new Promise(() => {}));
  const poll = vi.mocked(agent.getTaskWorkflow);
  const running = { status: 'running', checkpoint_id: null, question: null };
  poll.mockResolvedValue(running);
  vi.useFakeTimers();
  try {
    render(<PageAssistantProvider pageKey="report"><R6ReportAssistant {...common} step={step} linkedFmea="fmea" linkedNode="cause" onWritten={vi.fn()} /></PageAssistantProvider>);
    const advance = async (seconds: number) => {
      await act(async () => { await vi.advanceTimersByTimeAsync(seconds * 1000); });
    };
    fireEvent.click(screen.getByRole('button', { name: step === 'd4' ? 'AI 分析根因' : 'AI 生成措施' }));
    await advance(0);
    const timer = screen.getByRole('timer');
    await advance(30);
    expect(timer).toHaveTextContent('已用 30 秒');
    poll.mockRejectedValueOnce({ code: 'ECONNABORTED' });
    await advance(1);
    expect(screen.queryByText(/正在重新连接/)).toBeNull();
    expect(screen.getByText('分析授权资料')).toBeVisible();
    await advance(29);
    expect(screen.getByRole('timer')).toBe(timer);
    expect(timer).toHaveTextContent('已用 60 秒');
    poll.mockRejectedValueOnce({ code: 'ERR_NETWORK' });
    await advance(1);
    expect(screen.getByText(/正在重新连接/)).toBeVisible();
    poll.mockResolvedValue({ ...running, status: 'completed', delivery: { kind: 'answer', message: '核对试验记录' } });
    await advance(1);
    expect(screen.getByText('核对试验记录')).toBeVisible();
    expect(screen.queryByRole('timer')).toBeNull();
    expect(screen.queryByText(/正在重新连接/)).toBeNull();
    poll.mockRejectedValue({ response: { status: 403 } });
    await advance(1);
    expect(screen.queryByText('核对试验记录')).toBeNull();
    expect(screen.getByText(/当前任务不可访问/)).toBeVisible();
    poll.mockClear();
    await advance(10);
    expect(poll).not.toHaveBeenCalled();
    expect(agent.createTask).toHaveBeenCalledOnce();
    expect(agent.launchTask).toHaveBeenCalledOnce();
    expect(agent.appendTaskMessage).not.toHaveBeenCalled();
  } finally {
    vi.useRealTimers();
  }
});

it('delivers a D4 answer as text and checks only the new proposal after changing angle', async () => {
  configureD4();
  const answer = '<b>已保存两条建议</b>';
  const completed = { status: 'completed', question: null, checkpoint_id: null };
  vi.mocked(agent.getTaskWorkflow).mockImplementation(async taskId => ({
    ...completed, delivery: taskId === 'task' ? { kind: 'answer', message: answer } : { kind: 'proposal' },
  }));
  vi.mocked(d4.listD4Candidates).mockResolvedValue({ page: 1, page_size: 20, items: [] });
  render(<PageAssistantProvider pageKey="report"><R6ReportAssistant {...common} step="d4" linkedFmea="fmea" linkedNode="cause" onWritten={vi.fn()} /></PageAssistantProvider>);
  fireEvent.click(screen.getByRole('button', { name: 'AI 分析根因' }));
  const dialog = within(await screen.findByRole('dialog'));
  expect(await dialog.findByText(answer)).toBeVisible();
  expect(dialog.getByText('本轮未保存建议。')).toBeVisible();
  expect(d4.listD4Candidates).not.toHaveBeenCalled();
  vi.mocked(agent.createTask).mockResolvedValue({ ...modelTask('model_d4_candidate_v1'), task_id: 'second' });
  fireEvent.click(await dialog.findByRole('button', { name: '换个角度' }));
  fireEvent.click(dialog.getByRole('button', { name: '重新生成' }));
  expect(await dialog.findByText('当前任务没有可见候选。')).toBeVisible();
  expect(dialog.queryByText(answer)).toBeNull();
  expect(agent.createTask).toHaveBeenLastCalledWith(expect.objectContaining({
    initial_text: 'analyze_d4_candidate_v1:revise:alternative',
  }), expect.any(AbortSignal));
  expect(d4.listD4Candidates).toHaveBeenCalledWith('report', 1, expect.any(AbortSignal), 'second');
  expect(d4.confirmD4).not.toHaveBeenCalled();
});

it('clears a terminal explanation when source access is revoked', async () => {
  configureD4();
  const message = '受限回答：交叉复测量具';
  vi.mocked(agent.getTaskWorkflow).mockResolvedValue({
    status: 'completed', question: null, checkpoint_id: null, delivery: { kind: 'no_result', message },
  });
  render(<PageAssistantProvider pageKey="report"><R6ReportAssistant {...common} step="d4" linkedFmea="fmea" linkedNode="cause" onWritten={vi.fn()} /></PageAssistantProvider>);
  fireEvent.click(screen.getByRole('button', { name: 'AI 分析根因' }));
  const dialog = within(await screen.findByRole('dialog'));
  expect(await dialog.findByText(message)).toBeVisible();
  vi.mocked(agent.getTaskWorkflow).mockRejectedValue({ response: { status: 403 } });
  await waitFor(() => expect(dialog.queryByText(message)).toBeNull(), { timeout: 3000 });
  expect(dialog.queryByRole('button', { name: '换个角度再试' })).toBeNull();
  expect(d4.listD4Candidates).not.toHaveBeenCalled();
});

it.each(['no_result', 'answer', 'failed'] as const)('offers another D5 attempt for %s without assuming a proposal', async kind => {
  configure('model_d5_proposal_r6_v1');
  vi.mocked(agent.getTaskWorkflow).mockResolvedValue({
    status: kind === 'failed' ? 'failed' : 'completed', question: null, checkpoint_id: null,
    delivery: { kind, message: ' ' },
  });
  render(<PageAssistantProvider pageKey="report"><R6ReportAssistant {...common} step="d5" onWritten={vi.fn()} /></PageAssistantProvider>);
  fireEvent.click(screen.getByRole('button', { name: 'AI 生成措施' }));
  const dialog = within(await screen.findByRole('dialog'));
  expect(await dialog.findByText(kind === 'failed' ? '分析失败。' : '本次分析没有返回可用结果。')).toBeVisible();
  expect(d5.listTaskD5Proposals).not.toHaveBeenCalled();
  expect(dialog.getByRole('button', { name: '查看报告历史建议' })).toBeEnabled();
  fireEvent.click(await dialog.findByRole('button', { name: '换个角度再试' }));
  await waitFor(() => expect(agent.createTask).toHaveBeenCalledTimes(2));
  expect(vi.mocked(agent.createTask).mock.calls[1][0].request_key).not.toEqual(vi.mocked(agent.createTask).mock.calls[0][0].request_key);
});

it('launches D4 using the linked cause and only writes the edited root after confirmation', async () => {
  configureD4();
  vi.mocked(d4.listD4Candidates).mockResolvedValue({ page: 1, page_size: 20, items: [{
    candidate_id: 'candidate', state: 'pending', version: 'v1', material_version: 'm1', original_text: '候选根因',
    supporting: [], opposing: [], missing_information: [], can_confirm: true, can_withdraw: true,
  }] });
  vi.mocked(d4.getD4Confirmation).mockResolvedValue({ candidate_id: 'candidate', current_root_text: '', material_version: 'm1', candidate_version: 'v1', can_confirm: true });
  const onWritten = vi.fn();
  const onReview = vi.fn();
  render(<PageAssistantProvider pageKey="report"><R6ReportAssistant {...common} step="d4" linkedFmea="fmea" linkedNode="cause" onReview={onReview} onWritten={onWritten} /></PageAssistantProvider>);
  fireEvent.click(screen.getByRole('button', { name: 'AI 分析根因' }));
  const dialog = within(await screen.findByRole('dialog', { name: 'AI 助手' }));
  const editor = await dialog.findByLabelText('最终根因');
  const process = within(dialog.getByRole('region', { name: '分析过程' }));
  const expand = process.getByRole('button', { name: '查看分析过程' });
  expect(expand).toHaveAttribute('aria-expanded', 'false');
  expect(process.queryByRole('list')).not.toBeInTheDocument();
  fireEvent.click(expand);
  expect(process.getAllByRole('listitem').map(item => item.textContent)).toEqual(['分析完成']);
  fireEvent.click(process.getByRole('button', { name: '收起分析过程' }));
  expect(process.queryByRole('list')).not.toBeInTheDocument();
  expect(editor).toBeVisible();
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
  let finishLaunch!: () => void;
  vi.mocked(agent.launchTask).mockImplementation(() => new Promise(resolve => {
    finishLaunch = () => resolve({ task_id: 'task', status: 'executed' });
  }));
  vi.mocked(agent.getTaskWorkflow).mockResolvedValue({ status: 'running', checkpoint_id: null, question: null });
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
  render(<PageAssistantProvider pageKey="report"><R6ReportAssistant {...common} step="d5" onWritten={onWritten} onReview={vi.fn()} /></PageAssistantProvider>);
  await user.click(screen.getByRole('button', { name: 'AI 生成措施' }));
  const dialog = within(await screen.findByRole('dialog', { name: 'AI 助手' }));
  await dialog.findByText('正在分析当前报告的授权资料。');
  const process = within(dialog.getByRole('region', { name: '分析过程' }));
  expect(process.getByText('分析授权资料')).toBeVisible();
  vi.mocked(agent.getTaskWorkflow).mockResolvedValue({ status: 'waiting', checkpoint_id: 'checkpoint', question: '是否按已验证根因继续？' });
  await dialog.findByText('是否按已验证根因继续？', undefined, { timeout: 3000 });
  expect(dialog.getByText('分析正在等待你的确认。')).toBeVisible();
  expect(process.getByText('等待员工确认')).toBeVisible();
  expect(process.queryByRole('button', { name: '收起分析过程' })).not.toBeInTheDocument();
  expect(agent.createTask).toHaveBeenCalledWith(expect.objectContaining({
    installation_id: 'installation', model_deployment_id: 'model',
  }), expect.any(AbortSignal));
  expect(dialog.queryByText('选择获准的分析配置')).not.toBeInTheDocument();
  expect(d5.listTaskD5Proposals).not.toHaveBeenCalled();
  await user.click(dialog.getByRole('button', { name: '按现有资料继续' }));
  expect(d5.listTaskD5Proposals).not.toHaveBeenCalled();
  finishLaunch();
  const first = await dialog.findByRole('checkbox', { name: '措施建议 1' }, { timeout: 3000 });
  expect(d5.listTaskD5Proposals).toHaveBeenCalledExactlyOnceWith('report', 'task', 1, expect.any(AbortSignal));
  const completed = within(dialog.getByRole('region', { name: '分析过程' }));
  const expand = completed.getByRole('button', { name: '查看分析过程' });
  expect(expand).toHaveAttribute('aria-expanded', 'false');
  await user.click(expand);
  expect(completed.getAllByRole('listitem').map(item => item.textContent)).toEqual(['分析授权资料', '等待员工确认', '分析完成']);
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

it.each(['d4', 'd5'] as const)('regenerates %s from authorized inputs and never sends draft facts or auto-adopts', async step => {
  const profile = step === 'd4' ? 'model_d4_candidate_v1' : 'model_d5_proposal_r6_v1';
  configure(profile);
  vi.mocked(listFMEAs).mockResolvedValue({ items: [], total: 0, page: 1, page_size: 20 });
  vi.mocked(getFMEA).mockResolvedValue({ graph_data: { nodes: [{ id: 'cause', type: 'FailureCause' }] } } as unknown as Awaited<ReturnType<typeof getFMEA>>);
  vi.mocked(agent.createTask).mockResolvedValueOnce(modelTask(profile))
    .mockRejectedValueOnce(new Error('response lost'))
    .mockResolvedValue({ ...modelTask(profile), task_id: 'second' });
  mockPendingSuggestions();
  const written = vi.fn();
  render(<PageAssistantProvider pageKey="report"><R6ReportAssistant {...common} step={step} linkedFmea="fmea" linkedNode="cause" onWritten={written} /></PageAssistantProvider>);
  fireEvent.click(screen.getByRole('button', { name: step === 'd4' ? 'AI 分析根因' : 'AI 生成措施' }));
  const dialog = within(await screen.findByRole('dialog'));
  await dialog.findByText(step === 'd4' ? '根因 task' : '措施 task');
  const input = dialog.getByLabelText('修改意见');
  const send = dialog.getByRole('button', { name: '重新生成' });
  fireEvent.change(input, { target: { value: '客户编号 ABC123' } });
  expect(send).toBeDisabled();
  fireEvent.change(input, { target: { value: '请精简，补充验证方法 ABC123' } });
  expect(dialog.getByText('仅发送修改方向 · 精简表述、补充验证方法')).toBeVisible();
  fireEvent.keyDown(input, { key: 'Enter', keyCode: 13, shiftKey: true });
  expect(agent.createTask).toHaveBeenCalledTimes(1);
  fireEvent.click(send);
  fireEvent.click(await dialog.findByRole('button', { name: '重试原任务' }));
  await dialog.findByText(step === 'd4' ? '根因 second' : '措施 second');
  const [first, second, retry] = vi.mocked(agent.createTask).mock.calls.map(([body]) => body);
  expect(second.request_key).not.toBe(first.request_key);
  expect(second).toEqual({ ...first, request_key: second.request_key, initial_text: first.initial_text + ':revise:concise,verify' });
  expect(retry).toEqual(second);
  expect(agent.launchTask).toHaveBeenLastCalledWith('second', expect.any(AbortSignal));
  expect(agent.appendTaskMessage).not.toHaveBeenCalled();
  expect(d4.confirmD4).not.toHaveBeenCalled();
  expect(d5.adoptD5Proposal).not.toHaveBeenCalled();
  expect(written).not.toHaveBeenCalled();
});

it('opens D4 and D5 history in the drawer without starting a task and rechecks access', async () => {
  vi.mocked(d4.listD4Candidates).mockResolvedValue({ page: 1, page_size: 20, items: [{
    candidate_id: 'old', state: 'pending', version: 'v1', material_version: 'm1', original_text: '第一轮根因',
    supporting: [], opposing: [], missing_information: [], can_confirm: false, can_withdraw: false,
  }] });
  vi.mocked(d5.listD5Proposals).mockResolvedValueOnce({ page: 1, page_size: 20, total: 1, items: [{
    proposal_id: 'old', task_id: 'previous', original_text: '第一轮措施', state: 'adopted', basis_current: true,
    can_adopt: false, can_withdraw: false, created_at: '2026-12-12',
  }] }).mockRejectedValue({ response: { status: 403 } });
  render(<PageAssistantProvider pageKey="report"><R6SuggestionHistory capaId="report" reportLabel="8D-123" /></PageAssistantProvider>);
  fireEvent.click(screen.getByRole('button', { name: 'AI 助手' }));
  const dialog = within(await screen.findByRole('dialog'));
  fireEvent.click(await dialog.findByRole('button', { name: '查看报告历史建议' }));
  await dialog.findByText('第一轮根因');
  await dialog.findByText('第一轮措施');
  fireEvent.click(dialog.getByRole('button', { name: '刷新建议' }));
  await waitFor(() => expect(dialog.queryByText('第一轮措施')).toBeNull());
  expect(agent.createTask).not.toHaveBeenCalled();
});

it('offers the current step in the same global assistant without starting a task on open or navigation', async () => {
  const tree = (step: 'd4' | 'd5') => <PageAssistantProvider pageKey="report">
    <R6ReportAssistant {...common} step={step} onWritten={vi.fn()} />
  </PageAssistantProvider>;
  const view = render(tree('d4'));
  fireEvent.click(screen.getByRole('button', { name: 'AI 助手' }));
  const window = await screen.findByRole('dialog', { name: 'AI 助手' });
  const chat = within(window);
  await chat.findByRole('button', { name: '分析当前报告的根因' });
  expect(chat.queryByRole('tab')).toBeNull();
  expect(agent.createTask).not.toHaveBeenCalled();
  view.rerender(tree('d5'));
  expect(screen.getByRole('dialog', { name: 'AI 助手' })).toBe(window);
  expect(chat.queryByRole('button', { name: '分析当前报告的根因' })).toBeNull();
  expect(agent.createTask).not.toHaveBeenCalled();
  configure('model_d5_proposal_r6_v1');
  vi.mocked(d5.listTaskD5Proposals).mockResolvedValue({ page: 1, page_size: 20, total: 0, items: [] });
  fireEvent.click(chat.getByRole('button', { name: '根据根因提出措施' }));
  await waitFor(() => expect(agent.createTask).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
    report_id: 'report', initial_text: 'deliver_d4_root_cause_candidate_v1',
  }), expect.any(AbortSignal)));
});

it.each([
  ['failed', '分析失败。', '分析失败'],
  ['cancelled', '分析已取消。可返回报告手工维护。', '分析已取消'],
  ['unavailable', '分析进度暂不可用。请核对当前任务，或返回报告手工维护。', '进度暂不可用'],
])('leaves %s visible with a return action and no result', async (status, message, observed) => {
  configure('model_d5_proposal_r6_v1');
  vi.mocked(agent.getTaskWorkflow).mockResolvedValue({ status, checkpoint_id: null, question: null });
  render(<PageAssistantProvider pageKey="report"><R6ReportAssistant {...common} step="d5" onWritten={vi.fn()} /></PageAssistantProvider>);
  fireEvent.click(screen.getByRole('button', { name: 'AI 生成措施' }));
  const dialog = within(await screen.findByRole('dialog'));
  expect(await dialog.findByText(message)).toBeVisible();
  const process = within(dialog.getByRole('region', { name: '分析过程' }));
  expect(process.getByText(observed)).toBeVisible();
  expect(process.queryByRole('button', { name: '查看分析过程' })).not.toBeInTheDocument();
  expect(dialog.getByRole('button', { name: '返回报告' })).toBeEnabled();
  expect(d5.listTaskD5Proposals).not.toHaveBeenCalled();
});

it.each([true, false])('reauthorizes the completed run after a denied in-flight poll (allowed=%s)', async allowed => {
  configure('model_d5_proposal_r6_v1');
  let finish!: () => void;
  vi.mocked(agent.launchTask).mockImplementation(() => new Promise(resolve => {
    finish = () => resolve({task_id:'task',status:'executed'});
  }));
  vi.mocked(agent.getTaskWorkflow).mockRejectedValueOnce({response:{status:403}});
  if (!allowed) vi.mocked(agent.getTaskWorkflow).mockRejectedValue({response:{status:403}});
  vi.mocked(d5.listTaskD5Proposals).mockResolvedValue({page:1,page_size:20,total:0,items:[]});
  render(<PageAssistantProvider pageKey="report"><R6ReportAssistant {...common} step="d5" onWritten={vi.fn()} /></PageAssistantProvider>);
  fireEvent.click(screen.getByRole('button', {name:'AI 生成措施'}));
  await screen.findByText('当前任务不可访问，请返回报告核对权限或来源。');
  expect(d5.listTaskD5Proposals).not.toHaveBeenCalled();
  finish();
  await waitFor(() => expect(agent.getTaskWorkflow).toHaveBeenCalledTimes(2));
  if (allowed) await screen.findByText('当前任务没有可填入的待审建议。');
  else {
    await screen.findByText('当前任务不可访问，请返回报告核对权限或来源。');
    expect(d5.listTaskD5Proposals).not.toHaveBeenCalled();
  }
  expect(agent.createTask).toHaveBeenCalledTimes(1);
  expect(agent.launchTask).toHaveBeenCalledTimes(1);
});

it('keeps one visible result and starts an independent alternative on follow-up after D4 confirmation', async () => {
  configure('model_d4_candidate_v1');
  vi.mocked(agent.createTask).mockResolvedValueOnce(modelTask('model_d4_candidate_v1'))
    .mockResolvedValue({ ...modelTask('model_d4_candidate_v1'), task_id: 'other' });
  vi.mocked(listFMEAs).mockResolvedValue({ items: [], total: 0, page: 1, page_size: 20 });
  vi.mocked(getFMEA).mockResolvedValue({ graph_data: { nodes: [{ id: 'cause', type: 'FailureCause' }] } } as Awaited<ReturnType<typeof getFMEA>>);
  vi.mocked(d4.listD4Candidates).mockImplementation(async (_report, _page, _signal, taskId) => {
    const adopted = taskId !== 'other' && vi.mocked(d4.confirmD4).mock.calls.length > 0;
    return { page: 1, page_size: 20, items: [{
      candidate_id: taskId ?? 'task', original_text: taskId === 'other' ? '第二个假设' : '第一个假设',
      state: adopted ? 'adopted' : 'pending', version: 'v1', material_version: 'm1',
      supporting: ['现场记录'], opposing: [], missing_information: [], can_confirm: !adopted, can_withdraw: false,
    }] };
  });
  vi.mocked(d5.listD5Proposals).mockResolvedValue({ page: 1, page_size: 20, total: 0, items: [] });
  vi.mocked(d4.getD4Confirmation).mockImplementation(async (_, id) => ({
    candidate_id: id, current_root_text: id === 'other' ? '第一个假设' : '', material_version: 'm1', candidate_version: 'v1', can_confirm: true,
  }));
  const onWritten = vi.fn();
  const tree = (hasRoot: boolean) => <PageAssistantProvider pageKey="report">
    <R6ReportAssistant {...common} step="d4" linkedFmea="fmea" linkedNode="cause" hasRoot={hasRoot} onWritten={onWritten} />
  </PageAssistantProvider>;
  const view = render(tree(false));
  fireEvent.click(screen.getByRole('button', { name: 'AI 分析根因' }));
  const chat = within(await screen.findByRole('dialog'));
  fireEvent.click(await chat.findByRole('button', { name: '是，填入 D4' }));
  await chat.findByText('已填入 D4。请在报告中录入根因验证。');
  view.rerender(tree(true));
  await chat.findByText('第一个假设');
  fireEvent.click(chat.getByRole('button', { name: '查看报告历史建议' }));
  await chat.findByRole('button', { name: '刷新候选' });
  await waitFor(() => expect(chat.getAllByText('第一个假设').filter(node => !node.closest('[hidden]'))).toHaveLength(1));
  expect(d5.listD5Proposals).not.toHaveBeenCalled();
  expect(chat.queryByRole('button', { name: '刷新建议' })).toBeNull();
  fireEvent.click(chat.getByRole('button', { name: '收起历史建议' }));
  const input = chat.getByLabelText('修改意见');
  fireEvent.change(input, { target: { value: '还有没有别的根因？' } });
  fireEvent.click(chat.getByRole('button', { name: '重新生成' }));
  await waitFor(() => expect(chat.getByLabelText('最终根因')).toHaveValue('第二个假设'));
  const [first, next] = vi.mocked(agent.createTask).mock.calls.map(([body]) => body);
  expect(next.initial_text).toBe('analyze_d4_candidate_v1:revise:alternative');
  expect(next.request_key).not.toBe(first.request_key);
  expect(next.derived_source_scope).toEqual(first.derived_source_scope);
  expect(d4.confirmD4).toHaveBeenCalledTimes(1);
  expect(onWritten).toHaveBeenCalledTimes(1);
});

const sourceItem = {
  verification_id: 'v1', token: 't1', root_cause_text: '夹具磨损', method: 'measurement',
  result: '间隙超差', cause_node_id: 'node', cause_label: '夹具定位偏差',
};
function openSourceReview(state = 'confirmable', items = [sourceItem], onConfirmed = vi.fn()) {
  configure('model_d5_proposal_r6_v1');
  vi.mocked(agent.listTaskInstallations).mockResolvedValueOnce({ items: [] });
  vi.mocked(client.get).mockResolvedValue({ data: { state, items } });
  vi.mocked(d5.listTaskD5Proposals).mockResolvedValue({ page: 1, page_size: 20, total: 0, items: [] });
  const view = render(<PageAssistantProvider pageKey="report"><R6ReportAssistant {...common} step="d5" onSourceConfirmed={onConfirmed} onWritten={vi.fn()} /></PageAssistantProvider>);
  fireEvent.click(screen.getByRole('button', { name: 'AI 生成措施' }));
  return view;
}

it('requires an explicit selection and declaration, refreshes both configurations and launches D5 once', async () => {
  const onConfirmed = vi.fn();
  openSourceReview('confirmable', [sourceItem, { ...sourceItem, verification_id: 'v2', token: 't2', result: '复测超差' }], onConfirmed);
  vi.mocked(client.post).mockResolvedValue({ data: { source_proof_issued: true } });
  const confirm = await screen.findByRole('button', { name: '确认来源完整覆盖并继续生成' });
  expect(client.get).toHaveBeenCalledWith('/capa/report/d5-source-confirmation', { signal: expect.any(AbortSignal) });
  expect(screen.getByRole('region', { name: '核对 D5 来源' })).toHaveTextContent(/夹具磨损.*Measurement.*间隙超差.*夹具定位偏差.*复测超差/);
  expect(confirm).toBeDisabled();
  fireEvent.click(screen.getByRole('radio', { name: '验证 2' }));
  expect(client.post).not.toHaveBeenCalled();
  expect(agent.createTask).not.toHaveBeenCalled();
  fireEvent.click(confirm);
  fireEvent.click(confirm);
  await waitFor(() => expect(agent.launchTask).toHaveBeenCalledTimes(1));
  expect(client.post).toHaveBeenCalledExactlyOnceWith('/capa/report/d5-source-confirmation', {
    verification_id: 'v2', token: 't2', declares_complete_coverage: true,
  }, { signal: expect.any(AbortSignal) });
  expect(onConfirmed).toHaveBeenCalledTimes(1);
  expect(agent.listTaskInstallations).toHaveBeenCalledTimes(2);
  expect(agent.listModelDeployments).toHaveBeenCalledTimes(2);
  expect(agent.createTask).toHaveBeenCalledTimes(1);
});

it.each([403, 409])('clears source details on rejected confirmation (%s)', async status => {
  openSourceReview();
  vi.mocked(client.post).mockRejectedValue({ response: { status } });
  fireEvent.click(await screen.findByText('确认来源完整覆盖并继续生成'));
  await screen.findByText(/未能确认来源/);
  expect(screen.queryByText(/夹具磨损/)).toBeNull();
  expect(agent.createTask).not.toHaveBeenCalled();
});

it('cancels a pending declaration on page exit and ignores its late success', async () => {
  const view = openSourceReview();
  let finish!: () => void;
  vi.mocked(client.post).mockImplementation(() => new Promise(resolve => {
    finish = () => resolve({ data: { source_proof_issued: true } });
  }));
  fireEvent.click(await screen.findByText('确认来源完整覆盖并继续生成'));
  view.unmount();
  expect(vi.mocked(client.post).mock.calls[0][2]?.signal?.aborted).toBe(true);
  finish();
  await Promise.resolve();
  expect(agent.listTaskInstallations).toHaveBeenCalledTimes(1);
  expect(agent.createTask).not.toHaveBeenCalled();
});

it.each([
  ['missing_verification', /缺少通过的验证/], ['missing_source', /缺少 FMEA 来源/], ['unavailable', /FMEA 访问权限/],
] as const)('explains %s and retains manual editing', async (state, message) => {
  openSourceReview(state, []);
  await screen.findByText(message);
  fireEvent.click(screen.getByText('返回报告手工维护 D5'));
  expect(client.post).not.toHaveBeenCalled();
  expect(agent.createTask).not.toHaveBeenCalled();
});

it('does not request source details when the D5 model is absent', async () => {
  vi.mocked(agent.listModelDeployments).mockResolvedValueOnce({ items: [] });
  openSourceReview();
  await screen.findByText(/没有可用的 D5 批准模型/);
  expect(client.get).not.toHaveBeenCalled();
});
