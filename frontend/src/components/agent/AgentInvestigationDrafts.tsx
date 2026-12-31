import { useEffect, useRef, useState } from "react";
import { Button } from "antd";
import { Link } from "react-router-dom";
import { decideInvestigation, listInvestigations, prepareInvestigation, type Investigation } from "../../api/agentTasks";
import type { AgentTask, ApprovalMode, RuntimeResult } from "../../types/agentTask";
import { readAgentCredential, readAgentIdentity } from "./useAgentTaskActivity";
import AgentResultSharing from "./AgentResultSharing";

const routes = {
  manual: "人工批准", direct: "全部权限 · 按任务授权直接保存", reviewing: "帮我批准 · 正在审核",
  clear: "帮我批准 · 分类通过", allow: "帮我批准 · 深化复核通过", deny: "帮我批准 · 深化复核拒绝",
  human: "帮我批准 · 深化复核转人工", unavailable: "帮我批准 · 自动审核未完成，转人工",
};
const statuses = {
  reviewing: "审核中", pending: "待人工批准", saved: "已保存", cancelled: "已取消", rejected: "已拒绝",
};

export default function AgentInvestigationDrafts({ task, result, identity, credential, mode, disabled, reloadMode }: {
  task: AgentTask; result?: RuntimeResult; identity: string; credential: string;
  mode: ApprovalMode; disabled: boolean; reloadMode: () => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const [page, setPage] = useState(1);
  const [snapshot, setSnapshot] = useState<Awaited<ReturnType<typeof listInvestigations>>>();
  const [revision, reload] = useState(0);
  const [notice, setNotice] = useState("");
  const [failed, setFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  const active = useRef<AbortController | null>(null);
  const retry = useRef<Parameters<typeof prepareInvestigation>[1] | null>(null);
  const taskId = task.task_id;
  const live = () => identity === readAgentIdentity() && credential === readAgentCredential();

  useEffect(() => () => active.current?.abort(), []);
  useEffect(() => {
    if (!expanded || busy) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const data = await listInvestigations(taskId, page, controller.signal);
        if (!controller.signal.aborted && live()) {
          setSnapshot(data);
          setFailed(false);
        }
      } catch {
        if (!controller.signal.aborted) {
          setSnapshot(undefined);
          setFailed(true);
        }
      }
      if (!controller.signal.aborted && live()) timer = setTimeout(load, 5000);
    }
    void load();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [taskId, identity, credential, page, revision, expanded, busy]);

  async function run(work: (signal: AbortSignal) => Promise<Investigation>) {
    if (active.current || disabled || !live()) return;
    const controller = new AbortController();
    active.current = controller;
    setBusy(true);
    setSnapshot(undefined);
    setNotice("");
    try {
      const item = await work(controller.signal);
      if (controller.signal.aborted || !live()) return;
      retry.current = null;
      setPage(1);
      setNotice(`调查材料${statuses[item.status]}，${routes[item.review]}。`);
    } catch (error) {
      if (controller.signal.aborted || !live()) return;
      const code = (error as { response?: { status?: number } }).response?.status;
      if (code && code < 500) retry.current = null;
      setNotice(code === 409 ? "模式、状态或来源已变化，请重新核对。" : "未确认操作结果，请检查记录后重试。");
      reloadMode();
    } finally {
      active.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  function prepare() {
    if (!result) return;
    const previous = retry.current;
    const body = previous?.result_id === result.result_id && previous.expected_mode === mode ? previous :
      { result_id: result.result_id, expected_mode: mode, idempotency_key: crypto.randomUUID() };
    retry.current = body;
    void run(signal => prepareInvestigation(taskId, body, signal));
  }

  if (!live()) return null;
  const ready = result && result.task_id === taskId &&
    result.sources.some(s => s.projection_id === "capa.d4.summary.masked.v1") &&
    result.sources.every(s => !/^(erp|mes|plm)\./.test(s.projection_id)) &&
    [...result.payload.support, ...result.payload.opposition, ...result.payload.missing_information].some(t => t.trim());
  const locked = disabled || busy;
  return <section aria-label="调查材料" style={{ marginBlock: 12 }}>
    <Button aria-expanded={expanded} disabled={busy} onClick={() => {
      setExpanded(!expanded);
      setSnapshot(undefined);
      setNotice("");
    }}>调查材料草稿</Button>
    {expanded && <>
      <p>仅在本任务内整理依据和待复核项。不会修改报告、提交单据或发出通知。</p>
      {ready && <Button disabled={locked} loading={busy} onClick={prepare}>
        {mode === "full" ? "授权并保存调查材料" : "申请保存调查材料"}
      </Button>}
      {notice && <p role="status">{notice}</p>}
      {failed && <p role="alert">暂时无法读取调查材料。<Button disabled={locked} onClick={() => reload(n => n + 1)}>重新读取</Button></p>}
      {snapshot?.page === page && <>
        {!snapshot.total && <p>本任务暂无申请。</p>}
        {snapshot.items.length < Math.min(snapshot.page_size, snapshot.total - (page - 1) * snapshot.page_size) &&
          <p>部分材料版本已变化，请根据最新结果重新申请。</p>}
        {snapshot.items.map(item => <article key={item.draft_id} style={{ marginBlock: 12 }}>
          <strong>{statuses[item.status]} · {routes[item.review]}</strong>
          <div><Link to={`/capa/${task.target_capa_id}`}>{item.document_no}</Link> · {new Date(item.created_at).toLocaleString()}</div>
          <details open={item.status === "pending"}>
            <summary>{item.status === "saved" ? "打开调查材料" : "核对拟保存内容"}</summary>
            {([["依据单据", item.references], ["支持依据", item.evidence], ["反对依据", item.opposition], ["待复核项", item.follow_up]] as const)
              .map(([label, lines]) => lines.length > 0 && <div key={label}><strong>{label}</strong>
                <ul>{lines.map((line, i) => <li key={i}>{line}</li>)}</ul>
              </div>)}
            <div>来源回执 {item.receipts.join("、")}</div>
            <div>版本摘要 {item.source_digest}</div>
            {item.status === "pending" && <>
              <Button disabled={locked} onClick={() => void run(s => decideInvestigation(item, "save", s))}>批准保存材料</Button>
              <Button disabled={locked} onClick={() => void run(s => decideInvestigation(item, "reject", s))}>拒绝保存材料</Button>
            </>}
            {["pending", "reviewing"].includes(item.status) &&
              <Button disabled={locked} onClick={() => void run(s => decideInvestigation(item, "cancel", s))}>取消材料申请</Button>}
            {item.status === "saved" && <>
              <p>交接时可单独共享这次完整分析结果，含建议。接收人仍须有来源查看权，不能操作本草稿。</p>
              <AgentResultSharing taskId={taskId} resultId={item.result_id} identity={identity} credential={credential} />
            </>}
          </details>
        </article>)}
        {snapshot.total > snapshot.page_size && <>
          <Button disabled={locked || page === 1} onClick={() => setPage(page - 1)}>上一页材料</Button>
          <Button disabled={locked || page * snapshot.page_size >= snapshot.total} onClick={() => setPage(page + 1)}>下一页材料</Button>
        </>}
      </>}
    </>}
  </section>;
}
