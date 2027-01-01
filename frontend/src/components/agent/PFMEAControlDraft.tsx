import { useEffect, useRef, useState } from "react";
import { Button, Input } from "antd";
import { Link } from "react-router-dom";
import { getPFMEAControls, previewPFMEAControl, savePFMEAControl } from "../../api/agentTasks";
import type {
  PFMEAControlChoices, PFMEAControlPreview, PFMEAControlProposal, PFMEAControlReceipt, RuntimeResult,
} from "../../types/agentTask";
import { readAgentCredential, readAgentIdentity } from "./useAgentTaskActivity";

interface Props {
  result: RuntimeResult;
  identity: string;
  credential: string;
  ids: string[];
}

export default function PFMEAControlDraft(props: Props) {
  const [open, setOpen] = useState(false);
  return <section aria-label="PFMEA 控制措施修订" style={{ overflowWrap: "anywhere", marginBlock: 8 }}>
    <Button aria-expanded={open} onClick={() => setOpen(!open)}>PFMEA 控制措施修订</Button>
    {open && <Revision key={JSON.stringify([props.identity, props.credential, props.result.task_id, props.result.result_id, props.ids])} {...props} />}
  </section>;
}

function Revision({ result, ids, identity, credential }: Props) {
  const [id, setId] = useState(ids[0]);
  const [choices, setChoices] = useState<PFMEAControlChoices>();
  const [step, setStep] = useState("");
  const [cause, setCause] = useState("");
  const [control, setControl] = useState("");
  const [proposed, setProposed] = useState("");
  const [reason, setReason] = useState("");
  const [review, setReview] = useState<{ proposal: PFMEAControlProposal; preview: PFMEAControlPreview }>();
  const [saved, setSaved] = useState<PFMEAControlReceipt>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(true);
  const [retry, setRetry] = useState(0);
  const active = useRef<AbortController | null>(null);
  const { task_id, result_id } = result;
  const current = () => identity === readAgentIdentity() && credential === readAgentCredential();

  function reset() {
    setStep("");
    setCause("");
    setControl("");
    setProposed("");
    setReason("");
    setReview(undefined);
    setSaved(undefined);
    setChoices(undefined);
  }

  useEffect(() => {
    const session = new AbortController();
    active.current = session;
    reset();
    setBusy(true);
    setError("");
    void getPFMEAControls(task_id, { result_id, fmea_id: id }, session.signal).then(data => {
      if (session.signal.aborted || identity !== readAgentIdentity() || credential !== readAgentCredential()) return;
      setChoices(data);
      setSaved(data.saved ?? undefined);
    }).catch(() => {
      if (!session.signal.aborted) setError("无法起草，请核对授权、任务依据和当前批准版本。");
    }).finally(() => {
      if (!session.signal.aborted) setBusy(false);
    });
    return () => session.abort();
  }, [identity, credential, task_id, result_id, id, retry]);

  const controls = choices?.controls ?? [];
  const steps = new Map(controls.map(c => [c.step_id, c.step]));
  const candidates = controls.filter(c => c.step_id === step);
  const causes = new Map(candidates.map(c => [c.cause_id, c]));
  const methods = candidates.filter(c => c.cause_id === cause);
  const chosen = methods.find(c => c.control_id === control);
  const pending = useRef(false);

  async function submit() {
    const signal = active.current?.signal;
    if (!choices || !chosen || busy || pending.current || !current() || !signal || signal.aborted) return;
    pending.current = true;
    setBusy(true);
    try {
      if (review) {
        const receipt = await savePFMEAControl(task_id, review.proposal, review.preview, signal);
        if (signal.aborted || !current()) return;
        reset();
        setSaved(receipt);
      } else {
        const proposal = { fmea_id: id, result_id, version_id: choices.version_id, step_id: step,
          cause_id: cause, control_id: control, proposed: proposed.trim(), reason: reason.trim() };
        const preview = await previewPFMEAControl(task_id, proposal, signal);
        if (!signal.aborted && current()) setReview({ proposal, preview });
      }
    } catch (error) {
      if (!signal.aborted && current()) {
        reset();
        const status = (error as { response?: { status?: number } })?.response?.status;
        setError(status === 409
          ? "预览已过期、修订冲突或依据已变化。请重新读取并核对批准版，必要时重新取证。"
          : "无法确认操作结果。请重新读取，核对权限、依据及版本，再决定是否重试。");
      }
    } finally {
      pending.current = false;
      if (!signal.aborted && current()) setBusy(false);
    }
  }

  if (!current()) return null;
  const field = { width: "100%", marginBottom: 8, minHeight: 32 };
  return <div style={{ paddingBlock: 12 }}>
    {ids.length > 1 && <label>PFMEA 证据文件<select aria-label="PFMEA 证据文件" style={field} disabled={busy} value={id}
      onChange={e => { reset(); setId(e.target.value); }}>
      {ids.map((item, index) => <option key={item} value={item}>来源 {index + 1} · {item}</option>)}
    </select></label>}
    {error && <p role="alert">{error} <Button onClick={() => setRetry(n => n + 1)}>重新读取</Button></p>}
    {busy && <p role="status">正在核对任务和文件…</p>}
    {saved ? <p role="status">已保存修订草稿 {saved.document_no} {saved.version}。
      <Link to={`/fmea/pfmea-wizard/${saved.fmea_id}`}>打开 PFMEA 办理评审</Link></p> : choices && <>
      <p><Link to={`/fmea/pfmea-wizard/${id}`}>{choices.document_no} {choices.version}</Link> · {choices.title}</p>
      {!controls.length ? <p>当前版本没有可单独修订的原因控制措施。</p> : review ? <>
        <Review preview={review.preview} />
        <Button disabled={busy} onClick={() => setReview(undefined)}>返回修改</Button>
        <Button type="primary" disabled={busy} onClick={() => void submit()}>确认保存修订草稿</Button>
      </> : <>
        <label>工序<select aria-label="工序" style={field} disabled={busy} value={step} onChange={e => {
          setStep(e.target.value); setCause(""); setControl(""); setProposed(""); setReason("");
        }}>
          <option value="">选择工序</option>
          {[...steps].map(([key, label]) => <option value={key} key={key}>{label}</option>)}
        </select></label>
        <label>失效模式与原因<select aria-label="失效模式与原因" style={field} disabled={!step || busy} value={cause} onChange={e => {
          setCause(e.target.value); setControl(""); setProposed(""); setReason("");
        }}>
          <option value="">选择失效原因</option>
          {[...causes].map(([key, c]) => <option value={key} key={key}>{c.mode} · {c.cause}</option>)}
        </select></label>
        <label>现行控制<select aria-label="现行控制" style={field} disabled={!cause || busy} value={control} onChange={e => {
          setControl(e.target.value); setProposed(""); setReason("");
        }}>
          <option value="">选择预防或探测措施</option>
          {methods.map(c => <option key={c.control_id} value={c.control_id}>
            {c.kind === "DetectionControl" ? "探测" : "预防"} · {c.name}
          </option>)}
        </select></label>
        {chosen && <>
          <p>原措施 · {chosen.name}</p>
          <label>拟改措施<Input.TextArea disabled={busy} maxLength={500} value={proposed} onChange={e => setProposed(e.target.value)} /></label>
          <label>修订原因<Input.TextArea disabled={busy} maxLength={500} value={reason} onChange={e => setReason(e.target.value)} /></label>
          <Button disabled={busy || !proposed.trim() || chosen.name.trim() === proposed.trim() || !reason.trim()}
            onClick={() => void submit()}>预览差异与控制计划影响</Button>
        </>}
      </>}
    </>}
  </div>;
}

function Review({ preview }: { preview: PFMEAControlPreview }) {
  const c = preview.control;
  return <>
    <strong>{c.step} · {c.kind === "DetectionControl" ? "探测控制" : "预防控制"}</strong>
    <p>{c.mode} · {c.cause}</p>
    {c.detection_step && <p>探测工序 · {c.detection_step}</p>}
    {c.shared && <p>此措施由多个原因共用，仅为选中原因创建副本。</p>}
    <p>原措施 · <del>{c.name}</del></p>
    <p>拟改为 · <ins>{preview.proposed}</ins></p>
    <p>修订原因 · {preview.reason}</p>
    <strong>本次核对的任务依据</strong>
    <ul>{preview.evidence.map((label, i) => <li key={i}>{label}</li>)}</ul>
    <strong>控制计划待复核行</strong>
    <p>仅列出本次取证文件中关联发生或探测工序的行。其他计划需在业务页核对。</p>
    {preview.impacts.map(row => <div key={row.item_id} style={{ borderLeft: "3px solid #8098b5", paddingLeft: 10, marginBlock: 8 }}>
      <Link to={`/control-plans/${row.cp_id}`}>{row.document_no} v{row.version}</Link>
      <div>{row.step_no || row.step_id} · {row.characteristic_no || row.item_id} {row.special_class}</div>
      <div>{row.product_characteristic} {row.process_characteristic}</div>
      <div>控制方法 · {row.control_method || "未填写"}</div>
      <div>抽样频率 · {row.sample_frequency || "未填写"}</div>
      <div>反应计划 · {row.reaction_plan || "未填写"}</div>
    </div>)}
    <p>预览有效至 {new Date(preview.expires_at * 1000).toLocaleTimeString()}。</p>
    <p>确认后 PFMEA 进入修订，评分与控制计划保持原值。正式审批后另行核对同步差异。</p>
  </>;
}
