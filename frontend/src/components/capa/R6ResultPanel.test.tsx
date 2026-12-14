import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import * as d4 from '../../api/capaR6';
import * as d5 from '../../api/d5Proposals';
import D4CandidatePanel from './D4CandidatePanel';
import R6ChatD5Results from './R6ChatD5Results';

vi.mock('../../api/capaR6', () => ({
  listD4Candidates: vi.fn(), getD4Confirmation: vi.fn(), getSourceDetails: vi.fn(), confirmD4: vi.fn(),
}));
vi.mock('../../api/d5Proposals', () => ({ listTaskD5Proposals: vi.fn(), adoptD5Proposal: vi.fn() }));

const candidate: d4.D4Candidate = {
  candidate_id: 'c1', state: 'pending', version: 'v1', material_version: 'm1', original_text: '定位销可能磨损',
  supporting: ['抽检 10 件，2 件超差', 'FMEA 将磨损列为可能原因'], opposing: ['尚未发现划痕'],
  missing_information: ['复测记录', '量具校验记录'], can_confirm: true, can_withdraw: false,
};
const detail: d4.SourceDetail = {
  kind: 'd4-candidate', item_id: 'c1', original_text: candidate.original_text, proof: { state: 'not_issued_by_confirmation' },
  sources: [{
    source_id: 'source', kind: 'report_snapshot', projection_id: 'capa.d2.snapshot.v1', version: 'v1',
    current_state: 'current', evidence: { text: 'D2 记录' }, evidence_url: '/api/capa/report/sources/d4-candidate/c1/evidence/source',
  }],
};

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(d4.listD4Candidates).mockResolvedValue({ page: 1, page_size: 20, items: [candidate] });
  vi.mocked(d4.getD4Confirmation).mockResolvedValue({
    candidate_id: 'c1', material_version: 'm1', candidate_version: 'v1', can_confirm: true, current_root_text: '已有根因',
  });
  vi.mocked(d4.getSourceDetails).mockResolvedValue(detail);
});
afterEach(cleanup);

it('keeps one editable conclusion, groups each evidence item and shows the original when edited', async () => {
  render(<D4CandidatePanel capaId="report" taskId="task" />);
  const editor = await screen.findByLabelText('最终根因');
  expect(editor).toHaveValue(candidate.original_text);
  const summary = screen.getByText('支持依据 2 项 · 反对依据 1 项 · 待补充 2 项');
  expect(screen.getByText(candidate.supporting[0])).not.toBeVisible();
  fireEvent.click(summary);
  expect(screen.getByText(candidate.supporting[0])).toBeVisible();
  for (const [label, entries] of [
    ['支持依据', candidate.supporting], ['反对依据', candidate.opposing], ['待补充', candidate.missing_information],
  ] as const) {
    const group = within(screen.getByRole('region', { name: label }));
    expect(group.getAllByRole('listitem').map(row => row.textContent)).toEqual(entries);
  }
  expect(d4.getSourceDetails).not.toHaveBeenCalled();
  const toggle = screen.getByRole('button', { name: '查看依据' });
  fireEvent.click(toggle);
  fireEvent.click(await screen.findByText('查看证据与版本'));
  expect(screen.getByText(/D2 记录/)).toBeVisible();
  expect(screen.queryByText(candidate.original_text, { selector: 'p' })).toBeNull();
  fireEvent.change(editor, { target: { value: '员工修订' } });
  fireEvent.click(screen.getByText('查看候选原文'));
  expect(screen.getByText(candidate.original_text, { selector: 'p' })).toBeVisible();
  fireEvent.click(toggle);
  expect(screen.queryByText(/D2 记录/)).toBeNull();
  expect(editor).toHaveValue('员工修订');
  expect(d4.confirmD4).not.toHaveBeenCalled();
});

it('refreshes after confirmation and still flags a later external material change', async () => {
  const adopted = { ...candidate, state: 'adopted' as const, version: 'v2', can_confirm: false };
  vi.mocked(d4.listD4Candidates)
    .mockResolvedValueOnce({ page: 1, page_size: 20, items: [candidate] })
    .mockResolvedValue({ page: 1, page_size: 20, items: [adopted] });
  render(<D4CandidatePanel capaId="report" taskId="task" />);
  fireEvent.click(await screen.findByRole('button', { name: '是，填入 D4' }));
  expect(await screen.findByText('已填入 D4')).toBeVisible();
  expect(screen.queryByText('操作已确认')).toBeNull();
  expect(screen.queryByLabelText('最终根因')).toBeNull();
  expect(screen.getByText(candidate.opposing[0])).not.toBeVisible();
  expect(screen.queryByText(/材料已更新/)).toBeNull();
  vi.mocked(d4.listD4Candidates).mockResolvedValue({
    page: 1, page_size: 20, items: [{ ...adopted, state: 'superseded', material_version: 'm2' }],
  });
  expect(await screen.findByText('已替代', {}, { timeout: 3500 })).toBeVisible();
  expect(screen.getByText(/材料已更新/)).toBeVisible();
});

it('requires rechecking a replacement if the employee changes the reviewed text', async () => {
  render(<D4CandidatePanel capaId="report" taskId="task" />);
  fireEvent.change(await screen.findByLabelText('写入方式'), { target: { value: 'replace' } });
  const confirm = screen.getByRole('button', { name: '是，填入 D4' });
  fireEvent.click(screen.getByLabelText('已核对全文替换差异'));
  expect(confirm).toBeEnabled();
  fireEvent.change(screen.getByLabelText('最终根因'), { target: { value: '修改后的根因' } });
  expect(confirm).toBeDisabled();
  expect(screen.getByLabelText('已核对全文替换差异')).not.toBeChecked();
});

it('opens evidence next to the chosen D5 suggestion without selecting it or repeating its text', async () => {
  vi.mocked(d5.listTaskD5Proposals).mockResolvedValue({
    page: 1, page_size: 20, total: 2, items: ['a', 'b'].map(id => ({
      proposal_id: id, task_id: 'task', original_text: '措施 ' + id, state: 'pending',
      basis_current: id === 'a', can_adopt: true, can_withdraw: false, created_at: '2026-01-01T00:00:00Z',
    })),
  });
  vi.mocked(d4.getSourceDetails).mockResolvedValue({ ...detail, kind: 'd5-proposal', item_id: 'a', original_text: '措施 a' });
  render(<R6ChatD5Results reportId="report" taskId="task" onWritten={vi.fn()} onLockChange={vi.fn()} />);
  const first = within(await screen.findByRole('region', { name: '措施建议 1' }));
  fireEvent.click(first.getByRole('button', { name: '查看依据' }));
  await first.findByRole('button', { name: '重新核对来源 source' });
  expect(first.queryByText('措施 a', { selector: 'p' })).toBeNull();
  expect(first.getByRole('checkbox')).not.toBeChecked();
  expect(screen.getByRole('checkbox', { name: '措施建议 2' })).toBeDisabled();
  expect(screen.getByRole('button', { name: '是，填入 D5' })).toBeDisabled();
  expect(d5.adoptD5Proposal).not.toHaveBeenCalled();
});
