import { useEffect, useRef, useState } from "react";
import { Button } from "antd";
import { Link } from "react-router-dom";
import { decideSCARDraft, listSCARDrafts, requestSCARDraft } from "../../api/agentTasks";
import { usePermission } from "../../hooks/usePermission";
import type { RuntimeResult, SCARDraft } from "../../types/agentTask";
import { readAgentCredential, readAgentIdentity } from "./useAgentTaskActivity";

export default function AgentSCARDrafts({ result, identity, credential }: {
  result: RuntimeResult;
  identity: string;
  credential: string;
}) {
  const { canEdit } = usePermission();
  const [expanded, setExpanded] = useState(false);
  const [drafts, setDrafts] = useState<SCARDraft[]>([]);
  const [supplier, setSupplier] = useState("");
  const [inspection, setInspection] = useState("");
  const [description, setDescription] = useState("");
  const [action, setAction] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const session = useRef<AbortController | null>(null);
  const attempt = useRef<{ input: string; key: string } | null>(null);
  const isCurrent = () => identity === readAgentIdentity() && credential === readAgentCredential();
  const suppliers = [...new Set(result.sources.flatMap(source =>
    source.projection_id === "supplier.read_quality" ? [source.source_object_id] : []))];
  const inspections = [...new Set(result.sources.flatMap(source =>
    source.projection_id === "iqc.read_inspection" ? [source.source_object_id] : []))];
  const supplierId = supplier || suppliers[0];
  const inspectionId = inspection || inspections[0];

  useEffect(() => {
    if (!expanded) return;
    const controller = new AbortController();
    session.current = controller;
    void listSCARDrafts(result.task_id, controller.signal).then(items => {
      if (!controller.signal.aborted && identity === readAgentIdentity() && credential === readAgentCredential()) setDrafts(items);
    }).catch(() => {
      if (!controller.signal.aborted && identity === readAgentIdentity() && credential === readAgentCredential()) {
        setNotice("无法读取 SCAR 草稿");
      }
    });
    return () => controller.abort();
  }, [expanded, result.task_id, identity, credential]);

  async function update(work: (signal: AbortSignal) => Promise<unknown>) {
    if (busy || !session.current || session.current.signal.aborted || !isCurrent()) return;
    const { signal } = session.current;
    setBusy(true);
    setNotice("");
    try {
      await work(signal);
      const items = await listSCARDrafts(result.task_id, signal);
      if (!signal.aborted && isCurrent()) setDrafts(items);
    } catch {
      if (!signal.aborted && isCurrent()) setNotice("操作未完成，请核对 SCAR 授权与来料批次。");
    } finally {
      setBusy(false);
    }
  }

  function submit() {
    const fields = { result_id: result.result_id, supplier_id: supplierId, inspection_id: inspectionId,
      description: description.trim(), requested_action: action.trim() };
    const input = JSON.stringify(fields);
    const key = attempt.current?.input === input ? attempt.current.key : crypto.randomUUID();
    attempt.current = { input, key };
    void update(async signal => {
      await requestSCARDraft(result.task_id, { ...fields, idempotency_key: key }, signal);
      if (!signal.aborted && isCurrent()) {
        attempt.current = null;
        setDescription("");
        setAction("");
      }
    });
  }

  if (!canEdit("scar") || !isCurrent()) return null;
  return <section aria-label="SCAR 草稿">
    <Button aria-expanded={expanded} onClick={() => setExpanded(value => !value)}>SCAR 草稿</Button>
    {expanded && <>
      {supplierId && inspectionId && <>
        <label>供应商<select value={supplierId} onChange={event => setSupplier(event.target.value)}>
          {suppliers.map(id => <option value={id} key={id}>{id}</option>)}
        </select></label>
        <label>来料检验<select value={inspectionId} onChange={event => setInspection(event.target.value)}>
          {inspections.map(id => <option value={id} key={id}>{id}</option>)}
        </select></label>
        <label>问题描述<textarea value={description} maxLength={2000} onChange={event => setDescription(event.target.value)} /></label>
        <label>要求措施<textarea value={action} maxLength={2000} onChange={event => setAction(event.target.value)} /></label>
        <Button disabled={busy || !description.trim() || !action.trim()} onClick={submit}>申请 SCAR 草稿</Button>
      </>}
      <ul>{drafts.map(draft => <li key={draft.draft_id}>
        <p><Link to={`/suppliers/${draft.supplier_id}`}>查看供应商</Link></p>
        <p>料号 {draft.part_no} · 批次 {draft.lot_no}</p>
        <p>{draft.description}</p>
        <p>{draft.requested_action}</p>
        {draft.status === "pending" ? <>
          <p>确认后保存草稿，供业务审批人核对并发单。</p>
          <Button disabled={busy} onClick={() => void update(signal =>
            decideSCARDraft(result.task_id, draft.draft_id, "save", signal))}>确认保存 SCAR 草稿</Button>
          <Button disabled={busy} onClick={() => void update(signal =>
            decideSCARDraft(result.task_id, draft.draft_id, "cancel", signal))}>取消 SCAR 申请</Button>
        </> : draft.scar_id ? <Link to={`/scars/${draft.scar_id}`}>查看已保存的 SCAR</Link> : <p>已取消</p>}
      </li>)}</ul>
      {notice && <p role="alert">{notice}</p>}
    </>}
  </section>;
}
