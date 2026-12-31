import { useEffect, useState } from "react";
import { Button } from "antd";
import { Link } from "react-router-dom";
import { decidePFMEARevisionDraft, listPFMEARevisionDrafts, requestPFMEARevisionDraft } from "../../api/agentTasks";
import { usePermission } from "../../hooks/usePermission";
import type { PFMEARevisionDraft, RuntimeResult } from "../../types/agentTask";
import PFMEAControlDraft from "./PFMEAControlDraft";
import { readAgentCredential, readAgentIdentity } from "./useAgentTaskActivity";

export default function AgentPFMEADrafts({ result, identity, credential }: {
  result: RuntimeResult;
  identity: string;
  credential: string;
}) {
  const { canEdit, canView } = usePermission();
  const [expanded, setExpanded] = useState(false);
  const [session, setSession] = useState<AbortController | null>(null);
  const [drafts, setDrafts] = useState<PFMEARevisionDraft[]>([]);
  const [selection, setSelection] = useState("");
  const [title, setTitle] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const isCurrent = () => identity === readAgentIdentity() && credential === readAgentCredential();
  const sourceIds = [...new Set(result.sources.flatMap(source =>
    source.projection_id === "fmea.read_failure_chain" ? [source.source_object_id] : []))];
  const fmea = selection || sourceIds[0];

  useEffect(() => {
    if (!expanded) return;
    const controller = new AbortController();
    setSession(controller);
    void listPFMEARevisionDrafts(result.task_id, controller.signal).then(items => {
      if (!controller.signal.aborted && identity === readAgentIdentity() && credential === readAgentCredential()) setDrafts(items);
    }).catch(() => {
      if (!controller.signal.aborted && identity === readAgentIdentity() && credential === readAgentCredential()) {
        setDrafts([]);
        setNotice("无法读取 PFMEA 草稿");
      }
    });
    return () => controller.abort();
  }, [expanded, result.task_id, identity, credential]);

  async function update(work: (signal: AbortSignal) => Promise<unknown>) {
    if (busy || !session || session.signal.aborted || !isCurrent()) return;
    setBusy(true);
    setNotice("");
    try {
      await work(session.signal);
      const items = await listPFMEARevisionDrafts(result.task_id, session.signal);
      if (!session.signal.aborted && isCurrent()) {
        setDrafts(items);
        setTitle("");
      }
    } catch {
      if (!session.signal.aborted && isCurrent()) {
        setDrafts([]);
        setNotice("操作未完成，请核对授权和 PFMEA 来源版本。");
      }
    } finally {
      setBusy(false);
    }
  }

  if (!fmea || !canEdit("fmea") || !isCurrent()) return null;
  const hasPlan = result.sources.some(s => s.projection_id === "cp.read_characteristics");
  return <>
    {(!hasPlan || canView("planning")) && <PFMEAControlDraft ids={sourceIds} result={result} identity={identity} credential={credential} />}
    <section aria-label="PFMEA 标题修订草稿">
      <Button aria-expanded={expanded} onClick={() => setExpanded(value => !value)}>PFMEA 标题修订草稿</Button>
      {expanded && <>
        <label>证据来源<select value={fmea} onChange={event => setSelection(event.target.value)}>
          {sourceIds.map(id => <option value={id} key={id}>{id}</option>)}
        </select></label>
        <label>拟改标题<input value={title} maxLength={200} onChange={event => setTitle(event.target.value)} /></label>
        <Button disabled={busy || !session || !title.trim()} onClick={() => void update(signal =>
          requestPFMEARevisionDraft(result.task_id, {
            result_id: result.result_id, fmea_id: fmea, proposed_title: title.trim(), idempotency_key: crypto.randomUUID(),
          }, signal))}>申请 PFMEA 草稿</Button>
        <ul>{drafts.map(draft => <li key={draft.draft_id}>
          <Link to={`/fmea/pfmea-wizard/${draft.fmea_id}`}>查看 PFMEA v{draft.source_version}</Link>
          <p>原标题 {draft.old_title}</p>
          <p>拟改标题 {draft.proposed_title}</p>
          <p>依据摘要 {draft.source_digest}</p>
          {draft.status === "pending" ? <>
            <Button disabled={busy} onClick={() => void update(signal =>
              decidePFMEARevisionDraft(result.task_id, draft.draft_id, "save", signal))}>批准保存 PFMEA 草稿</Button>
            <Button disabled={busy} onClick={() => void update(signal =>
              decidePFMEARevisionDraft(result.task_id, draft.draft_id, "cancel", signal))}>取消 PFMEA 申请</Button>
          </> : <p>{draft.status === "draft" ? "已保存修订草稿" : "已取消"}</p>}
        </li>)}</ul>
        {notice && <p role="alert">{notice}</p>}
      </>}
    </section>
  </>;
}
