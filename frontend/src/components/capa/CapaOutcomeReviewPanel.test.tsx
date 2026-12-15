import { render, screen, fireEvent, configure, act } from '@testing-library/react';
import { App } from 'antd';
import { BrowserRouter } from 'react-router-dom';
import { beforeEach, afterAll, it, expect, vi } from 'vitest';
import * as capaApi from '../../api/capa';
import CapaOutcomeReviewPanel from './CapaOutcomeReviewPanel';
import i18n from '../../i18n';
import type { CapaOutcomeReview } from '../../types/capaOutcomeReview';

vi.mock('../../api/capa', async () => ({
  ...await vi.importActual<typeof import('../../api/capa')>('../../api/capa'),
  getCapaOutcomeReview: vi.fn(),
}));
configure({ testIdAttribute: 'data-e2e' });
afterAll(() => { configure({ testIdAttribute: 'data-testid' }); void i18n.changeLanguage('en-US'); });
const id = '00000000-0000-4000-8000-000000000001';
const source = '00000000-0000-4000-8000-000000000004';
const fixture: CapaOutcomeReview = {
  report_id: id, status: 'D8_APPROVAL_PENDING', contract: 'capa.outcome-review.v1',
  review_round_id: '00000000-0000-4000-8000-000000000002', revision: '1'.repeat(64), binding_status: 'pending',
  d5_measures: [], corrective_actions: [], effectiveness_verifications: [],
  core: { d4_root_cause: '扭矩不足', d5_correction: '更换扭矩控制工具', d6_verification: '实施后复测合格', d7_prevention: '更新点检要求' },
  verifications: [{
    verification_id: '00000000-0000-4000-8000-000000000003', capa_id: id,
    root_cause_text: '扭矩不足', method: 'observation', result: '复测合格',
    is_verified: true, conclusion: 'passed', evidence_attachments: [{ name: '<img src=x onerror=alert(1)>', url: 'https://untrusted.invalid/private' }],
    source_ref: { fmea_id: source, cause_node_id: 'cause-1' },
    verified_by: id, verified_at: '2026-10-23T00:00:00Z', created_at: '2026-10-23T00:00:00Z',
  }],
  d7_actions: [{ action_id: id, capa_id: id, action: 'confirmed', status: 'pending', fmea_id: source,
    failure_mode_node_id: 'fm-1', failure_cause_node_id: 'cause-1', match_source: 'linked',
    prevention_control_node_id: 'pc-1', prevention_control_name_before: '原点检', prevention_control_name_after: '新版点检',
    reason: '现场确认', acted_by: id, acted_at: '2026-10-23T00:00:00Z' }],
  doc_gate: { decision_id: id, analysis_id: source, audit_run_id: null, factory_id: id, revision: 0,
    decision: 'passed', no_affected_confirmed: false, version_snapshot: [{ doc_type: 'fmea', doc_id: source }],
    defer_reason: null, defer_owner: null, defer_deadline: null, waiver_reason: null, waiver_items: null,
    decided_by: source, decided_at: '2026-10-23T12:34:56Z' },
  documents: [{ module: 'fmea', object_id: source, version_id: id, sha256: 'a'.repeat(64) },
    { module: 'planning', object_id: id, version_id: source, sha256: 'b'.repeat(64) }], decision: null,
  supplement: { text: '补充说明', review_scope: 'unreviewed_supplement', updated_by: null, updated_at: null },
};
it.each(['zh-CN', 'en-US'])('shows read-only gate decision and waiver responsibility in %s', async language => {
  await i18n.changeLanguage(language);
  const value = structuredClone(fixture);
  value.doc_gate!.waiver_reason = '<img src=x onerror=alert(1)> historical item removed';
  value.doc_gate!.waiver_items = [{ doc_type: 'control_plan', doc_id: id, target_key: 'removed-item', field: 'control_method' }];
  vi.mocked(capaApi.getCapaOutcomeReview).mockResolvedValue(value);
  render(view());
  const section = await screen.findByTestId('capa-outcome-doc-gate');
  expect(section).toHaveTextContent(language === 'zh-CN' ? '文档门禁决定' : 'Document gate decision');
  expect(section).toHaveTextContent(language === 'zh-CN' ? '已通过' : 'Passed');
  expect(section).toHaveTextContent(value.doc_gate!.waiver_reason);
  expect(section).toHaveTextContent('removed-item');
  expect(section).toHaveTextContent(source);
  expect(section).toHaveTextContent('2026-10-23T12:34:56Z');
  expect(section.querySelector('img,input,textarea,a')).toBeNull();
});

it('shows explicit no-affected confirmation and honest absent historical gate', async () => {
  const value = structuredClone(fixture); value.doc_gate!.no_affected_confirmed = true;
  vi.mocked(capaApi.getCapaOutcomeReview).mockResolvedValue(value);
  const { unmount } = render(view());
  expect(await screen.findByTestId('capa-outcome-doc-gate')).toHaveTextContent('已确认无受影响文档');
  unmount();
  vi.mocked(capaApi.getCapaOutcomeReview).mockResolvedValue({ ...fixture, status: 'ARCHIVED', doc_gate: null });
  render(view('A', 'ARCHIVED'));
  expect(await screen.findByTestId('capa-outcome-doc-gate')).toHaveTextContent('无历史门禁决定记录');
});

it.each(['missing', 'pending null', 'partial', 'malformed waiver'])('rejects incomplete gate context: %s', async kind => {
  const value: any = structuredClone(fixture);
  if (kind === 'missing') delete value.doc_gate;
  if (kind === 'pending null') value.doc_gate = null;
  if (kind === 'partial') delete value.doc_gate.decided_by;
  if (kind === 'malformed waiver') value.doc_gate.waiver_items = 'not a list';
  vi.mocked(capaApi.getCapaOutcomeReview).mockResolvedValue(value);
  render(view()); await screen.findByRole('alert');
  expect(changed).toHaveBeenLastCalledWith(null);
});

const deferred = <T,>() => { let resolve!: (v: T) => void; let reject!: (e: unknown) => void;
  const promise = new Promise<T>((r, j) => { resolve = r; reject = j; }); return { promise, resolve, reject }; };
const changed = vi.fn();
const view = (identity = 'A', status = 'D8_APPROVAL_PENDING') => <App><BrowserRouter><CapaOutcomeReviewPanel
  reportId={id} status={status} canApprove credentialIdentity={identity} onReviewChange={changed}
/></BrowserRouter></App>;
beforeEach(async () => { await i18n.changeLanguage('zh-CN'); vi.clearAllMocks(); vi.mocked(capaApi.getCapaOutcomeReview).mockResolvedValue(structuredClone(fixture)); });

it('shows actual complete DTO materials, source versions and escaped evidence; supplement is not reviewed core', async () => {
  render(view());
  expect(await screen.findByText('实施后复测合格')).toBeInTheDocument();
  expect(screen.getByText('更换扭矩控制工具')).toBeInTheDocument();
  expect(screen.getByText('结案后补充，未纳入本次审核')).toBeInTheDocument();
  expect(screen.getByTestId('capa-outcome-core')).not.toHaveTextContent('补充说明');
  expect(screen.getByTestId('capa-outcome-core')).not.toHaveTextContent('有效');
  expect(screen.getByText('新版点检')).toBeInTheDocument();
  expect(screen.getByTestId('capa-outcome-d7')).toHaveTextContent('待确认');
  expect(screen.getByTestId('capa-outcome-d7')).not.toHaveTextContent('已验证');
  expect(screen.getByText('a'.repeat(64))).toBeInTheDocument();
  expect(screen.getByText('b'.repeat(64))).toBeInTheDocument();
  expect(screen.getByText(/<img src=x onerror=alert\(1\)>/)).toBeInTheDocument();
  expect(document.querySelector('img,iframe,object,embed')).toBeNull();
  expect(document.querySelector('a[href^="https:"]')).toBeNull();
  expect(changed).toHaveBeenLastCalledWith(fixture);
});

it.each(['D8_CLOSURE', 'ARCHIVED'])('exposes immutable core semantics in %s for employee acceptance', async status => {
  vi.mocked(capaApi.getCapaOutcomeReview).mockResolvedValue({ ...fixture, status, binding_status: 'legacy_unversioned', review_round_id: null });
  render(view('A', status));
  await screen.findByText('实施后复测合格');
  expect(screen.getByTestId('capa-outcome-core')).toHaveAttribute('data-readonly', 'true');
});

it.each([401, 403, 404, 409])('withdraws a prior token before reload and on %s, without partial material fallback', async status => {
  render(view()); await screen.findByText('实施后复测合格');
  const read = deferred<CapaOutcomeReview>(); vi.mocked(capaApi.getCapaOutcomeReview).mockReturnValueOnce(read.promise);
  fireEvent.click(screen.getByRole('button', { name: '重新加载审核材料' }));
  expect(changed).toHaveBeenLastCalledWith(null);
  expect(screen.queryByText('实施后复测合格')).not.toBeInTheDocument();
  await act(async () => read.reject({ response: { status } }));
  expect(changed).toHaveBeenLastCalledWith(null);
  expect(screen.getByRole('alert')).toBeInTheDocument();
});

it.each(['success', 'denial'])('same-document identity change aborts old requests and ignores late %s', async result => {
  const old = deferred<CapaOutcomeReview>(); vi.mocked(capaApi.getCapaOutcomeReview).mockReturnValueOnce(old.promise);
  const { rerender, unmount } = render(view('A'));
  const firstSignal = vi.mocked(capaApi.getCapaOutcomeReview).mock.calls[0][1]!;
  rerender(view('B')); await screen.findByText('实施后复测合格');
  expect(firstSignal.aborted).toBe(true);
  const calls = vi.mocked(capaApi.getCapaOutcomeReview).mock.calls;
  const lastSignal = calls[calls.length - 1][1]!;
  const publishedCount = changed.mock.calls.length;
  await act(async () => result === 'success' ? old.resolve({ ...fixture, revision: 'c'.repeat(64), core: { ...fixture.core, d5_correction: 'OLD PRIVATE' } }) : old.reject({ response: { status: 403 } }));
  expect(changed).toHaveBeenCalledTimes(publishedCount);
  expect(screen.queryByText('OLD PRIVATE')).not.toBeInTheDocument();
  expect(screen.getByText('实施后复测合格')).toBeInTheDocument();
  unmount(); expect(lastSignal).toBeInstanceOf(AbortSignal);
});

it.each(['legacy_unversioned', 'unverifiable', 'verified'] as const)('labels %s honestly without offering pending expectations', async binding_status => {
  vi.mocked(capaApi.getCapaOutcomeReview).mockResolvedValue({ ...fixture, status: 'D8_CLOSURE', binding_status, review_round_id: null,
    decision: binding_status === 'verified' ? { action: 'approved', actor_id: id, operated_at: '2026-10-23T00:00:00Z', audit_id: source } : null });
  render(view('A', 'D8_CLOSURE')); await screen.findByText('实施后复测合格');
  expect(screen.getByTestId('capa-outcome-binding')).toHaveTextContent(binding_status === 'legacy_unversioned' ? '历史记录，未绑定审核版本' : binding_status === 'unverifiable' ? '无法验证审核绑定' : '已核对审核版本');
  expect(screen.queryByRole('button', { name: /审批|驳回/ })).not.toBeInTheDocument();
});

it.each(['missing documents', 'wrong report', 'missing core', 'wrong status', 'missing necessary source', 'unknown source shape'])('fails closed for partial or mismatched DTO: %s', async kind => {
  const value: any = structuredClone(fixture);
  if (kind === 'missing documents') delete value.documents;
  if (kind === 'wrong report') value.report_id = source;
  if (kind === 'missing core') delete value.core.d6_verification;
  if (kind === 'wrong status') value.status = 'ARCHIVED';
  if (kind === 'missing necessary source') value.documents = [];
  if (kind === 'unknown source shape') value.verifications[0].source_ref = { object_id: source, node_id: 'cause-1', version: 'v1', module: 'fmea' };
  vi.mocked(capaApi.getCapaOutcomeReview).mockResolvedValue(value);
  render(view()); await screen.findByRole('alert');
  expect(changed).toHaveBeenLastCalledWith(null);
  expect(screen.queryByText('实施后复测合格')).not.toBeInTheDocument();
});


it('keeps ordinary formal materials visible after 30 seconds without browser persistence', async () => {
  const write = vi.spyOn(localStorage, 'setItem');
  render(view()); await screen.findByText('实施后复测合格');
  expect(write).not.toHaveBeenCalled();
  const writes = write.mock.calls.length;
  vi.useFakeTimers();
  try {
    await act(async () => { vi.advanceTimersByTime(31000); });
    expect(screen.getByText('实施后复测合格')).toBeInTheDocument();
    expect(changed).toHaveBeenLastCalledWith(fixture);
    expect(write.mock.calls.length).toBe(writes);
  } finally { vi.useRealTimers(); write.mockRestore(); }
});

it('aborts an in-flight read on close and ignores its later denial', async () => {
  const read = deferred<CapaOutcomeReview>(); vi.mocked(capaApi.getCapaOutcomeReview).mockReturnValueOnce(read.promise);
  const { unmount } = render(view());
  const signal = vi.mocked(capaApi.getCapaOutcomeReview).mock.calls[0][1]!;
  unmount(); expect(signal.aborted).toBe(true);
  const count = changed.mock.calls.length;
  await act(async () => read.reject({ response: { status: 403 } }));
  expect(changed).toHaveBeenCalledTimes(count);
});

it.each([true, false])('shows supplement audit responsibility or honest null fallback (available=%s)', async available => {
  const supplement = { text: '结案补充但未审核', review_scope: 'unreviewed_supplement' as const,
    updated_by: available ? source : null, updated_at: available ? '2026-10-24T12:34:56Z' : null };
  vi.mocked(capaApi.getCapaOutcomeReview).mockResolvedValue({ ...fixture, status: 'D8_CLOSURE',
    binding_status: 'legacy_unversioned', supplement });
  render(view('A', 'D8_CLOSURE')); await screen.findByText('结案补充但未审核');
  const section = screen.getByTestId('capa-outcome-supplement');
  expect(section).toHaveTextContent('结案后补充，未纳入本次审核');
  expect(section).toHaveTextContent(available ? `${source} · 2026-10-24T12:34:56Z` : '— · —');
  expect(section).not.toHaveTextContent('已批准');
  expect(screen.getByTestId('capa-outcome-core')).not.toHaveTextContent(supplement.text);
});


it('shows every formal D5 measure as reviewed material with its source binding', async () => {
  const value = { ...structuredClone(fixture), d5_measures: [{
    measure_id: id, proposal_id: source, final_text: '<b>FORMAL D5 SENTINEL</b>',
    adopted_by: id, adopted_at: '2026-11-14T00:00:00Z', revision_id: id, proof_id: source,
    text_version: 'a'.repeat(64), sources: [{ source_id: id, projection_id: 'fmea.failure_cause.reference.v1',
      factory_id: id, product_line_code: 'LINE-A', fmea_id: source, node_id: 'cause-1', node_hmac: 'b'.repeat(64) }],
  }] };
  vi.mocked(capaApi.getCapaOutcomeReview).mockResolvedValue(value);
  render(view());
  const section = await screen.findByTestId('capa-outcome-d5');
  expect(section).toHaveTextContent('<b>FORMAL D5 SENTINEL</b>');
  expect(section).toHaveTextContent('cause-1');
  expect(section.querySelector('b,input,textarea,a')).toBeNull();
});

it('strictly distinguishes corrected/local v2 from historical v1 and renders nonexecution',async()=>{
 const {isCompleteOutcomeReview}=await import('../../types/capaOutcomeReview');
 const value:any={...structuredClone(fixture),contract:'capa.outcome-review.v2',local_closure:{eligible:true,prevention:{revision_id:id,revision_no:1,predecessor_id:null,actor_id:id,created_at:'2026-11-16',reason:'local only',text:'local prevention',basis:'physical',analysis_id:null,analysis_method:null,input_bindings:{},candidates:[],channels:null,sources:[]},manual_analysis:null,propagation:{revision_id:source,revision_no:1,predecessor_id:null,actor_id:id,created_at:'2026-11-16',reason:'restricted round',text:null,basis:null,analysis_id:null,analysis_method:null,input_bindings:{},candidates:[],sources:[],channels:{lessons:'NOT_EXECUTED',knowledge:'NOT_EXECUTED',lateral:'NOT_EXECUTED',supplier_risk:'NOT_EXECUTED'}}}};
 for(const kind of ['prevention','propagation'])Object.assign(value.local_closure[kind],{root_snapshot_revision_id:id,report_snapshot_sources:[{source_id:source,kind:'report_snapshot',module:'capa',object_id:id,projection_id:'capa.d2.snapshot.v1',version:'1',snapshot_id:source,factory_id:id,product_line_code:'line'}]});
 expect(isCompleteOutcomeReview({...value,local_closure:{...value.local_closure,prevention:{...value.local_closure.prevention,root_snapshot_revision_id:'invalid'}}},id,fixture.status)).toBe(false);
 expect(isCompleteOutcomeReview(value,id,fixture.status)).toBe(true);
 expect(isCompleteOutcomeReview({...value,contract:'capa.outcome-review.v1'},id,fixture.status)).toBe(false);
 expect(isCompleteOutcomeReview({...value,local_closure:{...value.local_closure,prevention:{...value.local_closure.prevention,revision_id:'wrong'}}},id,fixture.status)).toBe(false);
 vi.mocked(capaApi.getCapaOutcomeReview).mockResolvedValue(value);render(view());
 expect(await screen.findByText(/NOT_EXECUTED/)).toBeInTheDocument();
});
