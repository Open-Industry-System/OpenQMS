import { useEffect, useRef, useState } from "react";
import { Button } from "antd";
import { Link } from "react-router-dom";
import { decideTaskDraft, listTaskDraftRequests, requestTaskDraft, setDraftApprovalMode } from "../../api/agentTasks";
import AgentInvestigationDrafts from "./AgentInvestigationDrafts";
import { usePermission } from "../../hooks/usePermission";
import type { AgentTask, ApprovalMode, DraftRequestPage, RuntimeResult } from "../../types/agentTask";
import { readAgentCredential, readAgentIdentity } from "./useAgentTaskActivity";

const modeLabels = { auto: "帮我批准", manual: "人工批准", full: "全部权限" };
const draftStatus = { pending: "待人工批准", saved: "已保存待验证草稿", cancelled: "已取消" };

export default function AgentDraftApprovals({ task, result, identity, credential }: {
  task: AgentTask;
  result?: RuntimeResult;
  identity: string;
  credential: string;
}) {
  const { canEdit, canCreate } = usePermission();
  const [page, setPage] = useState(1);
  const [revision, refresh] = useState(0);
  const [snapshot, setSnapshot] = useState<DraftRequestPage | null>(null);
  const [selection, select] = useState("0");
  const [notice, setNotice] = useState("");
  const [pending, setPending] = useState(false);
  const operation = useRef<AbortController | null>(null);
  const taskId = task.task_id;
  const currentIdentity = () => identity === readAgentIdentity() && credential === readAgentCredential();

  useEffect(() => () => operation.current?.abort(), []);
  useEffect(() => {
    const controller = new AbortController();
    void listTaskDraftRequests(taskId, page, controller.signal).then(value => {
      if (!controller.signal.aborted && identity === readAgentIdentity() && credential === readAgentCredential())
        setSnapshot(value);
    }).catch(() => {
      if (!controller.signal.aborted) {
        setSnapshot(null);
        setNotice("无法读取草稿申请");
      }
    });
    return () => controller.abort();
  }, [taskId, page, revision, identity, credential]);

  async function execute(work: (signal: AbortSignal) => Promise<unknown>, resetPage = false) {
    if (operation.current || !currentIdentity()) return;
    const controller = new AbortController();
    operation.current = controller;
    setPending(true);
    setNotice("");
    try {
      await work(controller.signal);
      if (!controller.signal.aborted && currentIdentity()) {
        if (resetPage) setPage(1);
        refresh(value => value + 1);
      }
    } catch (error) {
      if (!controller.signal.aborted && currentIdentity()) {
        const status = (error as { response?: { status?: number } })?.response?.status;
        if (status === 401 || status === 403 || status === 404) setSnapshot(null);
        setNotice(status === 409 ? "状态或来源已变化，请重新核对后操作。" : "草稿操作未确认，请重试。");
        refresh(value => value + 1);
      }
    } finally {
      if (!controller.signal.aborted) {
        operation.current = null;
        setPending(false);
      }
    }
  }

  if (!currentIdentity()) return null;
  const mode = snapshot?.approval_mode ?? task.approval_mode;
  const candidates = result?.payload.conditional_recommendations ?? [];
  const candidateIndex = candidates[Number(selection)] ? Number(selection) : 0;
  const canRequest = canEdit("capa");
  return <section aria-label="草稿申请" style={{ overflowWrap: "anywhere" }}>
    <label>草稿权限模式<select aria-label="草稿权限模式" value={mode} disabled={!snapshot || pending}
      onChange={event => {
        const value = event.target.value as ApprovalMode;
        void execute(async signal => {
          const updated = await setDraftApprovalMode(taskId, value, signal);
          if (!signal.aborted && currentIdentity())
            setSnapshot(previous => previous && { ...previous, approval_mode: updated.approval_mode });
        });
      }}>
      {Object.entries(modeLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
    </select></label>
    <p>模式用于之后的新申请。8D 待验证草稿在三种模式下均需人工批准。</p>
    {mode === "full" && <p>自动保存范围内草稿。跨模块草稿仍须逐项确认。</p>}
    {canCreate("agent_task") && !task.model_deployment && <AgentInvestigationDrafts task={task} result={result}
      identity={identity} credential={credential} mode={mode} disabled={!snapshot || pending}
      reloadMode={() => refresh(value => value + 1)} />}
    {canRequest && result && candidates.length > 0 && <>
      <label>候选建议<select value={candidateIndex} onChange={event => select(event.target.value)}>
        {candidates.map((candidate, index) => <option key={index} value={index}>{candidate}</option>)}
      </select></label>
      <Button disabled={!snapshot || pending} onClick={() => void execute(signal => requestTaskDraft(taskId, {
        result_id: result.result_id, recommendation_index: candidateIndex, idempotency_key: crypto.randomUUID(),
      }, signal), true)}>申请保存待验证草稿</Button>
    </>}
    <ul>{snapshot?.items.map(item => <li key={item.request_id}>
      <p>{draftStatus[item.status]} · 提出时的模式 {modeLabels[item.approval_mode]}</p>
      <Link to={`/capa/${task.target_capa_id}`}>目标报告 {task.target_capa_id}</Link>
      <p>{item.proposed_text}</p>
      <p>依据摘要 {item.source_digest}</p>
      {item.status === "pending" && <>
        {canRequest && <Button disabled={pending} onClick={() => void execute(signal =>
          decideTaskDraft(taskId, item.request_id, "save", signal))}>批准保存草稿</Button>}
        <Button disabled={pending} onClick={() => void execute(signal =>
          decideTaskDraft(taskId, item.request_id, "cancel", signal))}>取消申请</Button>
      </>}
    </li>)}</ul>
    {snapshot && snapshot.total > snapshot.page_size && <>
      <Button disabled={pending || page === 1} onClick={() => setPage(value => value - 1)}>上一页草稿申请</Button>
      <Button disabled={pending || page * snapshot.page_size >= snapshot.total} onClick={() => setPage(value => value + 1)}>下一页草稿申请</Button>
    </>}
    {notice && <p role="alert">{notice}</p>}
  </section>;
}
