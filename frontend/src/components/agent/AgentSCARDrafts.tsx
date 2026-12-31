import { useEffect, useRef, useState } from "react";
import { Button, Input } from "antd";
import { Link } from "react-router-dom";
import { decideSCARDraft, listSCARBatches, listSCARDrafts, previewSCARDraft, requestSCARDraft, type SCARBatch } from "../../api/agentTasks";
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
  const [batches, setBatches] = useState<SCARBatch[] | null>(null);
  const [inspection, setInspection] = useState("");
  const [description, setDescription] = useState("");
  const [action, setAction] = useState("");
  const [prepared, setPrepared] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const session = useRef<AbortController | null>(null);
  const attempt = useRef<{ input: string; key: string } | null>(null);
  const isCurrent = () => identity === readAgentIdentity() && credential === readAgentCredential();
  const batch = batches?.find(item => item.inspection_id === inspection);
  const { supplier_id: supplierId, inspection_id: inspectionId } = batch ?? {};
  const resultRef = useRef(result);
  resultRef.current = result;

  useEffect(() => {
    if (!expanded) return;
    const controller = new AbortController();
    session.current = controller;
    setBatches(null);
    setDrafts([]);
    setNotice("");
    const live = () => !controller.signal.aborted && identity === readAgentIdentity() && credential === readAgentCredential();
    void Promise.allSettled([
      listSCARDrafts(result.task_id, controller.signal),
      listSCARBatches(resultRef.current, controller.signal),
    ]).then(([history, options]) => {
      if (!live()) return;
      if (history.status === "fulfilled") setDrafts(history.value);
      else setNotice("无法读取 SCAR 草稿");
      if (options.status === "fulfilled") {
        setBatches(options.value);
        if (!options.value.some(item => item.inspection_id === inspection)) {
          if (inspection) resetText();
          setInspection(options.value[0]?.inspection_id ?? "");
        }
      } else {
        resetText();
        setNotice("无法读取拒收批次，请核对调查依据和当前授权。");
      }
    });
    return () => controller.abort();
  }, [expanded, result.task_id, result.result_id, identity, credential]);

  function resetText() {
    setDescription("");
    setAction("");
    setPrepared(false);
    setNotice("");
    attempt.current = null;
  }

  async function prepare() {
    if (!supplierId || !inspectionId) return;
    if (busy || !session.current || session.current.signal.aborted || !isCurrent()) return;
    const { signal } = session.current;
    setBusy(true);
    setNotice("");
    try {
      const preview = await previewSCARDraft(result.task_id, {
        result_id: result.result_id, supplier_id: supplierId, inspection_id: inspectionId,
      }, signal);
      if (signal.aborted || !isCurrent()) return;
      setDescription(preview.description);
      setAction(preview.requested_action);
      setPrepared(true);
    } catch (error) {
      if (!signal.aborted && isCurrent()) {
        if (accessLost(error)) {
          setBatches(null);
          setDrafts([]);
        }
        setNotice("无法起草。请核对供应商与拒收批次是否匹配、检验是否已更正，以及当前授权。");
      }
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  }

  async function update(work: (signal: AbortSignal) => Promise<unknown>) {
    if (busy || !session.current || session.current.signal.aborted || !isCurrent()) return;
    const { signal } = session.current;
    setBusy(true);
    setNotice("");
    try {
      await work(signal);
      const items = await listSCARDrafts(result.task_id, signal);
      if (!signal.aborted && isCurrent()) setDrafts(items);
    } catch (error) {
      if (!signal.aborted && isCurrent()) {
        setDrafts([]);
        if (accessLost(error)) {
          setBatches(null);
          resetText();
        }
        setNotice("操作未完成，请核对 SCAR 授权与来料批次。");
      }
    } finally {
      setBusy(false);
    }
  }

  function submit() {
    if (!supplierId || !inspectionId) return;
    const fields = { result_id: result.result_id, supplier_id: supplierId, inspection_id: inspectionId,
      description: description.trim(), requested_action: action.trim() };
    const input = JSON.stringify(fields);
    const key = attempt.current?.input === input ? attempt.current.key : crypto.randomUUID();
    attempt.current = { input, key };
    void update(async signal => {
      await requestSCARDraft(result.task_id, { ...fields, idempotency_key: key }, signal);
      if (!signal.aborted && isCurrent()) {
        resetText();
      }
    });
  }

  if (!canEdit("scar") || !isCurrent()) return null;
  return <section aria-label="SCAR 草稿" style={{ overflowWrap: "anywhere" }}>
    <Button disabled={busy} aria-expanded={expanded} onClick={() => setExpanded(value => !value)}>SCAR 草稿</Button>
    {expanded && <>
      {supplierId && inspectionId ? <div style={{ display: "grid", gridTemplateColumns: "minmax(0, 1fr)", gap: 10, marginTop: 12 }}>
        <label>来料检验<select style={{ width: "100%" }} disabled={busy} value={inspectionId} onChange={event => {
          resetText();
          setInspection(event.target.value);
        }}>
          {batches?.map(item => <option value={item.inspection_id} key={item.inspection_id}>
            {item.inspection_no} · {item.supplier_no} · {item.lot_no}
          </option>)}
        </select></label>
        <div><Link to={`/suppliers/${supplierId}`}>核对供应商</Link> · <Link to={`/iqc/inspections/${inspectionId}`}>核对检验单</Link></div>
        <Button disabled={busy || !!description || !!action} onClick={prepare}>按拒收记录起草</Button>
        {prepared && <div role="status">已根据检验记录填写，请核对并补充具体异常。尚未保存或发单。</div>}
        <label>问题描述<Input.TextArea disabled={busy} rows={4} value={description} maxLength={2000} onChange={event => setDescription(event.target.value)} /></label>
        <label>要求措施<Input.TextArea disabled={busy} rows={5} value={action} maxLength={2000} onChange={event => setAction(event.target.value)} /></label>
        <Button type="primary" disabled={busy || !description.trim() || !action.trim()} onClick={submit}>申请 SCAR 草稿</Button>
      </div> : batches && <p>请在同一次调查中取得对应供应商和来料拒收记录，再准备整改草稿。</p>}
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

function accessLost(error: unknown) {
  const status = (error as { response?: { status?: number } } | null)?.response?.status;
  return status !== undefined && [401, 403, 404, 409].includes(status);
}
