import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Select, Space, Typography } from 'antd';
import { appendTaskMessage, createTask, getTaskWorkflow, launchTask, listModelDeployments, listTaskInstallations } from '../../api/agentTasks';
import { getFMEA, listFMEAs } from '../../api/fmea';
import type { AgentTask, ModelChoice, TaskCreate, TaskMessageCreate, TaskWorkflow } from '../../types/agentTask';
import { taskOutcome } from '../agent/taskOutcome';
import { modelInstallation } from '../agent/controlledModelChoices';
import D5SourceReview from './D5SourceReview';
import D4CandidatePanel from './D4CandidatePanel';
import R6ChatD5Results from './R6ChatD5Results';
import D5ProposalPanel from './D5ProposalPanel';
import ElapsedTime from '../agent/ElapsedTime';
import AssistantChat from '../agent/AssistantChat';
import { usePageAssistant } from '../agent/PageAssistant';
import { interpretFeedback } from './r6Feedback';
import { useCapaChildRequests, useCapaCredentialIdentity } from './useCapaViewRequests';

type Step = 'd4' | 'd5';
type Source = { fmeaId: string; causeId: string };
interface Props {
  reportId: string;
  reportLabel: string;
  step: Step;
  productLine: string;
  linkedFmea?: string | null;
  linkedNode?: string | null;
  canStart?: boolean;
  hasRoot?: boolean;
  onWritten: () => void;
  onSourceConfirmed?: () => void;
  onReview?: () => void;
}

const progressErrors = {
  timeout: '正在等待分析进度更新。',
  disconnected: '暂时无法读取进度，正在重新连接。',
  denied: '当前任务不可访问，请返回报告核对权限或来源。',
};
const terminal = new Set(['completed', 'failed', 'cancelled']);
const workflowProgress = new Map([
  ['ready', { label: '任务已就绪', message: '任务已就绪。' }],
  ['running', { label: '分析授权资料', message: '正在分析当前报告的授权资料。' }],
  ['waiting', { label: '等待员工确认', message: '分析正在等待你的确认。' }],
  ['completed', { label: '分析完成', message: '分析已结束。' }],
  ['failed', { label: '分析失败', message: '分析失败。' }],
  ['cancelled', { label: '分析已取消', message: '分析已取消。可返回报告手工维护。' }],
  ['paused', { label: '分析已暂停', message: '分析已暂停。请核对当前任务，或返回报告手工维护。' }],
  ['blocked_capability', { label: '分析受阻', message: '当前任务缺少可用的分析能力。可返回报告手工维护。' }],
  ['unavailable', { label: '进度暂不可用', message: '分析进度暂不可用。请核对当前任务，或返回报告手工维护。' }],
]);
const profiles = { d4: 'model_d4_candidate_v1', d5: 'model_d5_proposal_r6_v1' } as const;
const analysisNames = { d4: 'analyze_d4', d5: 'suggest_d5' } as const;
const alternativeAction = { name: 'alternative_d4', label: '分析其他可能根因' } as const;
const actions = { d4: 'AI 分析根因', d5: 'AI 生成措施' } as const;
const httpStatus = (error: unknown) => (error as { response?: { status?: number } })?.response?.status;

type HistoryProps = { capaId: string; onChanged?: () => void; step?: Step };

function Suggestions({ capaId, onChanged, step }: HistoryProps) {
  const [showD5, setShowD5] = useState(false);
  const d4 = <D4CandidatePanel capaId={capaId} onChanged={onChanged} />;
  const d5 = <D5ProposalPanel capaId={capaId} suggestionsOnly onChanged={onChanged} />;
  if (step === 'd4') return <>{d4}
    <Button type="link" aria-expanded={showD5} onClick={() => setShowD5(value => !value)}>
      {showD5 ? '收起 D5 历史措施' : '查看 D5 历史措施'}
    </Button>
    {showD5 && d5}
  </>;
  return <>{d4}{d5}</>;
}

export function R6SuggestionHistory(props: HistoryProps & { reportLabel: string; stepLabel?: string }) {
  const chat = usePageAssistant();
  const label = ['8D 报告 ' + props.reportLabel, props.stepLabel].filter(Boolean).join(' · ');
  return chat.open ? chat.render(<AssistantChat key={chat.pageKey} contextLabel={label} onShowTasks={chat.close}
    report={{ id: props.capaId, history: <Suggestions {...props} /> }}>
    <p>我可以帮你核对这份报告的建议和依据，也可以回答质量管理问题。</p>
  </AssistantChat>) : null;
}

export default function R6ReportAssistant(props: Props) {
  const { identity } = useCapaCredentialIdentity();
  const chat = usePageAssistant();
  return <AssistantSession key={JSON.stringify([identity, chat.pageKey, props.reportId, props.step])} {...props} chat={chat} />;
}

function AssistantSession(props: Props & { chat: ReturnType<typeof usePageAssistant> }) {
  const { chat } = props;
  const [started, setStarted] = useState(false);
  const begin = () => { setStarted(true); chat.show(); };
  const contextLabel = '8D 报告 ' + props.reportLabel + (props.step === 'd4' ? ' · D4 根因分析' : ' · D5 永久纠正措施');
  return <>
    {(props.canStart !== false || started) && <Button type="primary" onClick={begin}>
      {started ? '查看分析对话' : props.hasRoot ? alternativeAction.label : actions[props.step]}
    </Button>}
    {chat.render(<AssistantConversation {...props} contextLabel={contextLabel} started={started} begin={begin}
      onShowTasks={chat.close} open={chat.open} onReview={() => { chat.close(); props.onReview?.(); }} />)}
  </>;
}

function AssistantConversation({ reportId, step, productLine, linkedFmea, linkedNode, open, onWritten, onReview, onSourceConfirmed, canStart, hasRoot, started, begin, contextLabel, onShowTasks }:
  Props & { open: boolean; started: boolean; begin: () => void; contextLabel: string; onShowTasks: () => void }) {
  const requests = useCapaChildRequests(reportId, step);
  const [models, setModels] = useState<(ModelChoice & { installation_id: string })[]>();
  const [reviewSource, setReviewSource] = useState(false);
  const [configRevision, setConfigRevision] = useState(0);
  const [modelId, setModelId] = useState('');
  const [source, setSource] = useState<Source>();
  const [task, setTask] = useState<AgentTask>();
  const [workflow, setWorkflow] = useState<TaskWorkflow>();
  const [observedProgress, setObservedProgress] = useState<string[]>([]);
  const [expandedTask, setExpandedTask] = useState<string>();
  const [progressError, setProgressError] = useState<keyof typeof progressErrors>();
  const [finishedLaunch, setFinishedLaunch] = useState<string>();
  const [notice, setNotice] = useState('正在准备当前报告的分析。');
  const [written, setWritten] = useState(false);
  const [creating, setCreating] = useState(false);
  const [retryCreate, setRetryCreate] = useState<{ body: TaskCreate; instruction: string }>();
  const [startError, setStartError] = useState('');
  const [sending, setSending] = useState(false);
  const [asked, setAsked] = useState('');
  const [replyNotice, setReplyNotice] = useState<{ question: string; text: string }>();
  const [revision, setRevision] = useState('');
  const alternative = step === 'd4' && !!hasRoot;
  const [resultLocked, setResultLocked] = useState(false);
  const [retryMessage, setRetryMessage] = useState<{ question: string; body: TaskMessageCreate }>();
  const createAttempt = useRef<TaskCreate>();
  const busy = useRef(false);
  const messageBusy = useRef(false);

  useEffect(() => {
    if (!started) return;
    const request = requests.begin();
    void Promise.all([listTaskInstallations(reportId, request.signal), listModelDeployments(request.signal)]).then(([plugins, models]) => {
      if (!request.current()) return;
      const approved = models.items.filter(model => model.profile === profiles[step]);
      const matchingModels = approved.flatMap(model => {
        const installation = modelInstallation(model, plugins.items);
        return installation ? [{ ...model, installation_id: installation.installation_id }] : [];
      });
      setReviewSource(step === 'd5' && approved.length > 0 && matchingModels.length === 0);
      setModels(matchingModels);
      setModelId(matchingModels.length === 1 ? matchingModels[0].deployment_id : '');
    }).catch(() => {
      if (request.current()) setNotice('无法读取分析配置。请返回报告手工维护，或重新打开报告后再试。');
    }).finally(request.finish);
    return request.cancel;
  }, [requests, reportId, step, started, configRevision]);

  function reloadConfiguration() {
    setReviewSource(false);
    setModels(undefined);
    setNotice('正在重新核对当前报告的分析配置。');
    setConfigRevision(value => value + 1);
  }

  const blocked = models?.length === 0;
  const model = models?.find(item => item.deployment_id === modelId);
  const installationId = model?.installation_id;
  async function start(body: TaskCreate, instruction = '') {
    if (busy.current || canStart === false) return;
    const request = requests.begin();
    if (!request.current()) return;
    busy.current = true;
    setStartError('');
    setCreating(true);
    setNotice('正在创建当前步骤的分析。');
    let created: AgentTask | undefined;
    try {
      const result = await createTask(body, request.signal);
      if (!request.current()) return;
      if (result.target_capa_id !== reportId || result.model_deployment?.deployment_id !== body.model_deployment_id ||
          result.model_deployment?.profile !== profiles[step] || result.preferred_installation_id !== body.installation_id) {
        setStartError('任务与当前报告或分析配置不符，请返回报告。');
        setRetryCreate(undefined);
        return;
      }
      created = result;
      setWorkflow(undefined);
      setObservedProgress([]);
      setExpandedTask(undefined);
      setProgressError(undefined);
      setAsked('');
      setReplyNotice(undefined);
      setRetryMessage(undefined);
      setRevision(instruction);
      setWritten(false);
      setResultLocked(false);
      setTask(result);
      setRetryCreate(undefined);
      if (result.status !== 'ready') {
        setNotice(result.status === 'completed' ? '正在检查任务结果。' : '任务当前无法启动，请检查报告或手工维护。');
        return;
      }
      setNotice('正在启动当前步骤的受控分析。');
      await launchTask(result.task_id, request.signal);
      if (request.current()) {
        // A poll may see the active run just as its runtime identity expires.
        // On launch completion ask the server again, never infer read access.
        setFinishedLaunch(result.task_id);
        setNotice('Agent 已结束处理，正在检查任务结果。');
      }
    } catch (error) {
      if (!request.current()) return;
      if (created) {
        setNotice('启动尚未确认，正在读取原任务状态。请勿重复发起。');
      } else if ([400, 401, 403, 404, 409, 422].includes(httpStatus(error) ?? 0)) {
        setRetryCreate(undefined);
        setStartError(step === 'd4' ? '当前根因、来源或权限不符合分析条件，请返回报告核对。' : '当前验证、来源或权限不符合分析条件，可返回报告手工维护 D5。');
      } else {
        setRetryCreate({ body, instruction });
        setStartError('未收到任务创建确认，可以重试同一次请求。');
      }
    } finally {
      if (request.current()) { busy.current = false; setCreating(false); }
      request.finish();
    }
  }

  // A single approved configuration starts automatically. Ambiguous inputs
  // remain an explicit choice inside this conversation.
  useEffect(() => {
    if (!open || canStart === false || !installationId || !modelId || (step === 'd4' && !source) || createAttempt.current) return;
    const body: TaskCreate = {
      report_id: reportId, installation_id: installationId, model_deployment_id: modelId,
      request_key: crypto.randomUUID(), initial_text: step === 'd4' ? 'analyze_d4_candidate_v1' : 'deliver_d4_root_cause_candidate_v1',
      ...(source && { derived_source_scope: { target_report_id: reportId, fmea_id: source.fmeaId, cause_node_id: source.causeId } }),
    };
    createAttempt.current = body;
    if (alternative) void start({ ...body, initial_text: body.initial_text + ':revise:alternative' }, alternativeAction.label);
    else void start(body);
  }, [open, installationId, modelId, source, reportId, step, canStart, alternative]);

  const taskId = task?.task_id;
  useEffect(() => {
    if (!open || !taskId) {
      setWorkflow(undefined);
      return;
    }
    const request = requests.begin();
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      let again = true;
      try {
        const value = await getTaskWorkflow(taskId!, request.signal);
        if (!request.current()) return;
        setWorkflow(value);
        setProgressError(undefined);
        if (workflowProgress.has(value.status)) {
          setObservedProgress(previous => previous[previous.length - 1] === value.status ? previous : [...previous, value.status]);
        }
        // A terminal explanation still derives from protected report inputs.
        // Revalidate while visible, just as the proposal panels do.
        again = !terminal.has(value.status) || value.delivery?.kind === 'answer' || value.delivery?.kind === 'no_result';
      } catch (error) {
        if (!request.current()) return;
        const status = httpStatus(error);
        const code = (error as { code?: string })?.code;
        const timeout = !status && (code === 'ECONNABORTED' || code === 'ETIMEDOUT');
        again = ![401, 403, 404].includes(status ?? 0);
        if (!again) setObservedProgress([]);
        // Only the public running marker can survive a slow read, never a question or result.
        setWorkflow(previous => timeout && previous?.status === 'running'
          ? { status: 'running', checkpoint_id: null, question: null } : undefined);
        setProgressError(!again ? 'denied' : timeout ? 'timeout' : 'disconnected');
      } finally {
        if (again && request.current()) timer = setTimeout(poll, 1000);
      }
    }
    void poll();
    return () => { clearTimeout(timer); request.cancel(); };
  }, [open, requests, taskId, finishedLaunch]);

  async function continueAnalysis(question: string, body: TaskMessageCreate) {
    if (!taskId || messageBusy.current) return;
    const request = requests.begin();
    if (!request.current()) return;
    messageBusy.current = true;
    setReplyNotice(undefined);
    setSending(true);
    try {
      await appendTaskMessage(taskId, body, request.signal);
      if (request.current()) { setAsked(question); setRetryMessage(undefined); }
    } catch (error) {
      if (!request.current()) return;
      if ([400, 401, 403, 404, 409, 422].includes(httpStatus(error) ?? 0)) {
        setRetryMessage(undefined);
        setReplyNotice({ question, text: '当前问题已变化或不可继续，请核对报告。' });
      } else {
        setRetryMessage({ question, body });
        setReplyNotice({ question, text: '未收到回复确认，可以重试原回复。' });
      }
    } finally {
      if (request.current()) { messageBusy.current = false; setSending(false); }
      request.finish();
    }
  }

  const question = workflow?.status === 'waiting' && workflow.question ? workflow.question : null;
  const questionKey = question ? JSON.stringify([workflow?.checkpoint_id, question]) : '';
  const done = workflow?.status === 'completed';
  const outcome = taskOutcome(workflow);
  const currentProgress = workflow && workflowProgress.get(workflow.status);
  const workflowMessage = workflow?.status === 'ready' ? notice : currentProgress?.message;
  const progress = progressError ? progressErrors[progressError] : workflowMessage || notice;
  const showProgress = !outcome;
  const timing = taskId && (progressError ? progressError === 'timeout'
    : !workflow || workflow.status === 'running' || (workflow.status === 'ready' && creating));
  const processExpanded = !done || expandedTask === taskId;
  const confirmed = () => { setWritten(true); onWritten(); };
  const canRevise = !!outcome && !creating && !resultLocked && !retryCreate && canStart !== false;
  const offerAlternative = step === 'd4' && (written || alternative);
  const analysis = (!started && canStart !== false) || (canRevise && offerAlternative)
    ? { name: offerAlternative ? alternativeAction.name : analysisNames[step],
        start: started ? () => regenerate('换个角度') : begin }
    : undefined;
  function regenerate(text: string) {
    const feedback = interpretFeedback(text);
    const initial = createAttempt.current;
    if (!initial || !canRevise || !feedback.commands || feedback.error) return;
    void start({
      ...initial, request_key: crypto.randomUUID(),
      initial_text: initial.initial_text + ':revise:' + feedback.commands,
    }, feedback.label);
  }

  if (!open) return null;
  return <AssistantChat contextLabel={contextLabel} onShowTasks={onShowTasks} report={{
    id: reportId,
    history: <Suggestions capaId={reportId} step={step} onChanged={onWritten} />,
    analysis,
  }} revision={canRevise ? {
    interpret: interpretFeedback, send: regenerate,
    examples: written && step === 'd4' ? [] : ['精简表述', '换个角度', step === 'd4' ? '说明依据' : '补充验证方法'],
  } : undefined}>
    {!started && <div>
      {step === 'd4' && <p>{alternative
        ? '可从 D2、D3 和 FMEA 重新分析。已填根因会保留，新增候选需单独确认。'
        : '你正在分析根因。我可以结合已保存的问题描述、临时措施和 FMEA，提出待验证的根因并说明依据。'}</p>}
      {step === 'd5' && <p>你正在制定永久纠正措施。我可以根据已验证的根因和来源，提出可执行的措施供你核对。</p>}
      {canStart === false && <Typography.Text type="secondary">当前报告可核对已有建议。新增分析需满足当前阶段和权限要求。</Typography.Text>}
    </div>}
    {started && <Space direction="vertical" size="small" style={{ display: 'flex', paddingBottom: 8 }}>
    <div style={{ marginLeft: 'auto', width: 'fit-content', background: 'var(--qf-green-dim, #eef5ef)', borderRadius: 12, padding: '8px 12px' }}>
      {revision ? '重新生成 · ' + revision : actions[step]}
    </div>
    {blocked && (reviewSource && canStart !== false
      ? <D5SourceReview reportId={reportId} reload={reloadConfiguration} onConfirmed={onSourceConfirmed} />
      : <Alert type="info" message={canStart === false ? '当前阶段或权限不允许生成建议。'
        : step === 'd5' ? '没有可用的 D5 批准模型，可继续手工维护。' : '当前报告没有可用的批准配置，可继续手工维护。'} />)}
    {models && !blocked && !task && !createAttempt.current && <>
      {models.length > 1 && <label>选择获准的模型 <Select aria-label="选择获准的模型" style={{ width: '100%' }}
        value={modelId || undefined} onChange={setModelId} options={models.map(item => ({ value: item.deployment_id, label: `${item.name} · ${item.version}` }))} /></label>}
      {step === 'd4' && <D4SourceChoice reportId={reportId} productLine={productLine} linkedFmea={linkedFmea} linkedNode={linkedNode} onSelect={setSource} />}
    </>}
    {showProgress && !blocked && !startError && <div role="status">{progress} {timing && <ElapsedTime key={taskId} />}</div>}
    {currentProgress && observedProgress.length > 0 && <section aria-label="分析过程">
      {done && <Button type="link" style={{ paddingInline: 0 }} aria-expanded={processExpanded}
        onClick={() => setExpandedTask(processExpanded ? undefined : taskId)}>
        {processExpanded ? '收起分析过程' : '查看分析过程'}
      </Button>}
      {!done && <Typography.Text strong>分析过程</Typography.Text>}
      {processExpanded && step === 'd4' && <p>按鱼骨图的六个方向（人、机、料、法、环、测）筛查，用 5Why 追问。证据不足时列出待验证项。</p>}
      {processExpanded && revision && <p>已保存的建议可在历史建议中核对。</p>}
      {processExpanded && model && <div><Typography.Text type="secondary">{model.name} · {model.version}</Typography.Text></div>}
      {processExpanded && <ol style={{ marginBlock: 0, paddingInlineStart: 22 }}>
        {observedProgress.map((status, index) => <li key={index}>{workflowProgress.get(status)?.label}</li>)}
      </ol>}
    </section>}
    {startError && <Alert type="warning" message={startError} />}
    {retryCreate && <Button disabled={creating || canStart === false} onClick={() => void start(retryCreate.body, retryCreate.instruction)}>重试原任务</Button>}
    {question && asked !== questionKey && <section aria-label="Agent 需要确认">
      <p>{question}</p>
      <Button type="primary" disabled={sending} onClick={() => void continueAnalysis(questionKey,
        retryMessage?.question === questionKey ? retryMessage.body : {
          content: JSON.stringify({ intent: step === 'd4' ? 'continue_d4' : 'continue_d5', additional_context: 'none' }),
          idempotency_key: crypto.randomUUID(),
        })}>{retryMessage?.question === questionKey ? '重试原回复' : '按现有资料继续'}</Button>
      <p>如需使用新增事实，请先回报告维护资料。</p>
    </section>}
    {question && replyNotice?.question === questionKey && <Alert type="warning" message={replyNotice.text} />}
    {question && asked === questionKey && <p>已确认按现有资料继续。</p>}
    {outcome?.message && <section aria-label="分析结果">
      {'notice' in outcome && <strong>{outcome.notice}</strong>}
      <p style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{outcome.message}</p>
      {outcome.kind === 'failed' && <p>如有已保存的建议，可在历史建议中核对。</p>}
      {canRevise && <Button onClick={() => regenerate('换个角度')}>换个角度再试</Button>}
    </section>}
    {taskId && outcome?.kind === 'proposal' && <fieldset disabled={creating} style={{ border: 0, padding: 0, margin: 0, minWidth: 0 }}>
      {step === 'd4'
        ? <D4CandidatePanel capaId={reportId} taskId={taskId} onChanged={confirmed} onLockChange={setResultLocked} />
        : <R6ChatD5Results reportId={reportId} taskId={taskId} onWritten={confirmed} onLockChange={setResultLocked} />}
    </fieldset>}
    {written && <Alert type="success" message={step === 'd4' ? '已填入 D4。请在报告中录入根因验证。' : '已填入 D5。请在报告中审核已采纳的措施。'} />}
    <Button onClick={onReview}>{written ? '返回报告审核' : reviewSource ? '返回报告手工维护 D5' : '返回报告'}</Button>
    </Space>}
  </AssistantChat>;
}

function D4SourceChoice({ reportId, productLine, linkedFmea, linkedNode, onSelect }: Pick<Props, 'reportId' | 'productLine' | 'linkedFmea' | 'linkedNode'> & { onSelect: (source: Source) => void }) {
  const requests = useCapaChildRequests(reportId, 'd4-source');
  const [page, setPage] = useState(1);
  const [total, setTotal] = useState(0);
  const [choices, setChoices] = useState<{ value: string; label: string }[]>([]);
  const [fmea, setFmea] = useState(linkedFmea ?? '');
  const [causes, setCauses] = useState<{ value: string; label: string }[]>([]);
  const [notice, setNotice] = useState('');
  const [selected, setSelected] = useState(false);
  useEffect(() => {
    const request = requests.begin();
    void listFMEAs({ page, page_size: 20, product_line: productLine }, request.signal).then(value => {
      if (!request.current()) return;
      setChoices(value.items.map(item => ({ value: item.fmea_id, label: `${item.document_no} · ${item.title}` })));
      setTotal(value.total);
    }).catch(() => { if (request.current()) setNotice('无法读取 FMEA 列表。'); }).finally(request.finish);
    return request.cancel;
  }, [page, productLine, requests]);
  useEffect(() => {
    setCauses([]);
    if (!fmea) return;
    const request = requests.begin();
    void getFMEA(fmea, request.signal).then(doc => {
      if (!request.current()) return;
      const options = (doc.graph_data?.nodes ?? []).filter(node => node.type === 'FailureCause').map(node => ({ value: node.id, label: node.name ?? node.id }));
      setCauses(options);
      if (fmea === linkedFmea && linkedNode && options.some(item => item.value === linkedNode)) {
        setSelected(true);
        onSelect({ fmeaId: fmea, causeId: linkedNode });
      } else if (options.length === 0) setNotice('此 FMEA 没有可用原因节点，请更换来源。');
    }).catch(() => { if (request.current()) setNotice('此 FMEA 不可用，请更换来源或手工维护。'); }).finally(request.finish);
    return request.cancel;
  }, [fmea, linkedFmea, linkedNode, onSelect, requests]);
  if (selected) return <p>已选定 D4 分析依据。</p>;
  const options = fmea && !choices.some(item => item.value === fmea)
    ? [{ value: fmea, label: fmea === linkedFmea ? '报告关联的 FMEA' : '已选 FMEA' }, ...choices] : choices;
  return <section aria-label="选择 D4 分析依据">
    <p>请选择本次分析使用的 FMEA 和原因节点。</p>
    <Select aria-label="FMEA 来源" placeholder="选择 FMEA" style={{ width: '100%' }} options={options}
      value={fmea || undefined} onChange={id => { setFmea(id); setNotice(''); setCauses([]); }} />
    {(page > 1 || total > 20) && <Space>
      <Button disabled={page <= 1} onClick={() => setPage(page - 1)}>上一页 FMEA</Button>
      <Button disabled={page * 20 >= total} onClick={() => setPage(page + 1)}>下一页 FMEA</Button>
    </Space>}
    <Select aria-label="原因节点" placeholder="选择原因节点" style={{ width: '100%', marginTop: 8 }} options={causes}
      disabled={causes.length === 0} onChange={causeId => { setSelected(true); onSelect({ fmeaId: fmea, causeId }); }} />
    {notice && <p role="status">{notice}</p>}
  </section>;
}
