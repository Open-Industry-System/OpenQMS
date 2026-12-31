import { Alert, App, Button, Drawer, Input, Radio, Space, Tag, theme } from "antd";
import { type CSSProperties, useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";

import { getImpactOverview, pfmeaImpactClient, saveImpactDecision, setImpactMapping } from "../../api/pfmeaImpact";
import type { FileImpact, ImpactCandidate, ImpactChoice, ImpactOverview } from "../../types/fmeaImpact";
import type { ImpactEvidence } from "../../types/pfmeaImpact";
import { formatDateTime } from "../../utils/dateTime";
import { DataCard } from "../design";
import { useCapaChildRequests } from "./useCapaViewRequests";
import "./FmeaImpactCard.css";

const conclusions = { impact_found: "建议更新", insufficient_evidence: "证据不足", no_impact_found: "未发现影响" };
const decisions = { update: "需要更新", skip: "本次不更新", verify: "待核实", resolved: "风险已确认处理" };
const revisions = { pending: "待更新", draft: "修订草稿", submitted: "已送审", approved: "新版已批准" };
const prompts = {
  update: "修订说明（选填）", skip: "本次不更新的理由（必填）",
  verify: "待核实事项（必填）", resolved: "新版已处理该风险的依据（必填）",
};

// Receipt labels may contain internal node or projection identifiers. Only
// link the approved snapshot excerpts, never render the identifier as prose.
function approvedExcerpts(file: FileImpact, measure: NonNullable<FileImpact["review"]>["measures"][number]) {
  return measure.evidence.filter(source => source.label.startsWith(`${file.type} ${file.approvedVersionLabel} · `));
}

function useImpactColors() {
  const { token } = theme.useToken();
  return {
    color: token.colorText,
    "--qf-text-primary": token.colorText,
    "--qf-text-secondary": token.colorTextSecondary,
    "--qf-bg-panel": token.colorBgContainer,
    "--qf-bg-elevated": token.colorFillQuaternary,
    "--qf-cyan": token.colorLink,
    "--qf-cyan-dim": token.colorPrimaryBg,
    "--qf-amber-dim": token.colorWarningBg,
    "--qf-divider": token.colorSplit,
    "--qf-border": token.colorBorderSecondary,
  } as CSSProperties;
}

function latest(file: FileImpact) {
  return file.decisions[file.decisions.length - 1]?.choice;
}

function canDecide(file: FileImpact) {
  return file.canDecide && file.status === "completed" && file.review?.freshness === "current"
    && (!latest(file) || latest(file) === "verify");
}

function fileStatus(file: FileImpact) {
  if (file.status === "running") return "自动评估中";
  if (file.status === "failed") return "暂未生成";
  const choice = latest(file);
  if (choice === "update") return revisions[file.revision ?? "pending"];
  if (choice) return decisions[choice];
  if (file.status === "stale") return "已过期";
  return file.review ? conclusions[file.review.conclusion] : "待核实";
}

function actionLabel(file: FileImpact) {
  if (file.canResolve) return "核对新版";
  if (canDecide(file)) return latest(file) === "verify" ? "继续核实" : "判断是否更新";
  if (latest(file) === "update") return "查看修订进度";
  if (file.review?.conclusion === "insufficient_evidence") return "查看缺口";
  return "查看依据";
}

function locateCard() {
  const card = document.getElementById("fmea-impact");
  card?.focus({ preventScroll: true });
  card?.scrollIntoView({ block: "center" });
}

// Poll only the read model. Every response replaces all authorized material,
// including an open detail view. A write invalidates any older in-flight poll.
export function useFmeaImpact(reportId?: string) {
  const colors = useImpactColors();
  const requests = useCapaChildRequests(reportId ?? "");
  const { message } = App.useApp();
  const [view, setView] = useState<ImpactOverview>();
  const [selected, setSelected] = useState<string>();
  const [generation, setGeneration] = useState(0);
  const previous = useRef<Set<string>>();
  const noticeKey = "capa-fmea-complete";
  const invalidate = () => {
    requests.invalidate();
    setView(undefined);
    setSelected(undefined);
    message.destroy(noticeKey);
    setGeneration(value => value + 1);
  };

  useEffect(() => {
    if (!reportId) return;
    let timer: ReturnType<typeof setTimeout>;
    const request = requests.begin();
    async function poll() {
      try {
        const data = await getImpactOverview(reportId!, request.signal);
        if (!request.current()) return;
        const items = data?.enabled ? data.items ?? [] : [];
        const ready = new Set(items.filter(f => f.status === "completed").map(f => f.taskId));
        const seen = previous.current;
        if (seen && Array.from(ready).some(id => !seen.has(id))) {
          void message.info({ key: noticeKey, content: "FMEA 影响评估已完成，请查看报告中的建议。" });
        }
        if (!ready.size) message.destroy(noticeKey);
        // A temporary lock conflict can produce an empty response between
        // two identical polls. Remember only opaque IDs for this report.
        previous.current = new Set([...(seen ?? []), ...ready]);
        setView(old => JSON.stringify(old) === JSON.stringify(data) ? old : data);
        setSelected(id => items.some(f => f.taskId === id && f.review) ? id : undefined);
        if (!data?.enabled) return;
      } catch {
        if (!request.current()) return;
        setSelected(undefined);
        setView(undefined);
        message.destroy(noticeKey);
      }
      timer = setTimeout(poll, 2500);
    }
    void poll();
    return () => {
      request.cancel();
      clearTimeout(timer);
      message.destroy(noticeKey);
    };
  }, [reportId, requests, message, generation]);

  if (!reportId || !view?.enabled || (!view.items?.length && !view.notices?.length && !view.candidates?.length)) return {};
  const items = view.items ?? [];
  const active = items.filter(f => f.status !== "stale" || f.canResolve);
  const history = items.filter(f => f.status === "stale" && !f.canResolve);
  const unconfirmed = view.candidates?.filter(candidate => !candidate.confirmed).length;
  const pending = new Set(active.filter(f => canDecide(f) && !latest(f)).map(f => f.fmeaId)).size;
  const follow = active.some(f => f.canResolve || latest(f) === "verify" || latest(f) === "update");
  const wait = view.notices?.find(note => note.startsWith("等待"));
  const label = pending ? `${pending} 份待决策` : active.some(f => f.status === "running") ? "自动评估中"
    : unconfirmed ? `${unconfirmed} 份待确认关联` : follow ? "待跟进" : wait ? "等待评估" : view.notices?.length || active.some(f => f.status === "failed"
      || (!latest(f) && f.review?.conclusion === "insufficient_evidence")) ? "待核实"
    : active.length ? "查看评估" : "历史评估";
  const file = items.find(f => f.taskId === selected);
  const row = (item: FileImpact) => (
    <article key={item.taskId} data-kind={item.type} aria-label={item.documentNo}>
      <div className="impact-row">
        <strong><Tag color={item.type === "DFMEA" ? "blue" : "cyan"}>{item.type}</Tag>
          {item.type === "DFMEA" ? "产品设计" : "制造过程"}</strong>
        <Tag color={canDecide(item) || item.canResolve ? "warning" : "default"}>{fileStatus(item)}</Tag>
      </div>
      <p>{item.summary || (item.status === "running" ? "正在核对根因、措施和批准版控制。"
        : item.status === "failed" ? "本轮暂未生成建议，请核对材料与评估状态。" : item.title)}</p>
      <div className="impact-row">
        <small>{item.documentNo} · {item.approvedVersionLabel}</small>
        {item.review && <Button size="small" type={canDecide(item) ? "primary" : "default"}
          onClick={() => setSelected(item.taskId)}>{actionLabel(item)}</Button>}
      </div>
    </article>
  );

  return {
    summary: <Button size="small" onClick={locateCard}>FMEA · {label}</Button>,
    card: <section id="fmea-impact" aria-label="FMEA 影响评估" tabIndex={-1} data-e2e="fmea-impact" style={colors}>
      <DataCard title="FMEA 影响评估" extra={<span role="status">{label}</span>}>
        {view.notices?.map((text, i) => <p className="impact-notice" key={i}>{text}</p>)}
        {!!view.candidates?.length && <details open={!!unconfirmed}>
          <summary>适用文件 · 已确认 {view.candidates.length - (unconfirmed ?? 0)} / {view.candidates.length}</summary>
          <p>逐份核对适用关系。确认后仅在宿主登记、授权及正式根因和措施均符合要求时自动评估。</p>
          {view.candidates.map(candidate => <Mapping key={candidate.token} reportId={reportId}
            candidate={candidate} reload={invalidate} />)}
        </details>}
        {active.map(row)}
        {history.length > 0 && <details><summary>历史评估（{history.length}）</summary>{history.map(row)}</details>}
      </DataCard>
    </section>,
    detail: file?.review && <ImpactDetail key={JSON.stringify([file.taskId, file.status, file.canDecide, file.canResolve, file.latestVersionId, file.decisions.length])}
        reportId={reportId} file={file} onClose={() => setSelected(undefined)} onDenied={invalidate}
        onSaved={() => { requests.invalidate(); setGeneration(value => value + 1); }} />,
  };
}

function Mapping({ reportId, candidate, reload }: {
  reportId: string; candidate: ImpactCandidate; reload: () => void;
}) {
  const { fmeaId, versionId, token, confirmed } = candidate;
  const requests = useCapaChildRequests(reportId, token);
  const { message } = App.useApp();
  const [saving, setSaving] = useState(false);

  async function change() {
    if (saving) return;
    const request = requests.begin();
    setSaving(true);
    try {
      await setImpactMapping(reportId, { fmeaId, versionId, token, confirm: !confirmed }, request.signal);
      if (request.current()) void message.success(confirmed ? "已解除关联" : "已确认关联");
    } catch {
      if (request.current()) void message.warning("关联未确认，请核对最新文件和依据。");
    } finally {
      if (request.current()) reload();
      request.finish();
    }
  }

  return <article aria-label={`适用文件 ${candidate.documentNo}`}>
    <strong>{candidate.type} · {candidate.documentNo} · {candidate.versionLabel}</strong>
    <div>{candidate.title}</div>
    <div>{candidate.basis}</div>
    <div className="impact-row">
      <small>{confirmed ? `已确认关联 · ${formatDateTime(candidate.confirmedAt!)}` : "待确认关联"}
        {!candidate.enrolled && " · 待宿主登记"}</small>
      {candidate.canChange && <Button size="small" loading={saving} onClick={() => void change()}>
        {confirmed ? "解除关联" : "确认关联"}</Button>}
    </div>
  </article>;
}

function ImpactDetail({ reportId, file, onClose, onSaved, onDenied }: {
  reportId: string; file: FileImpact; onClose: () => void; onSaved: () => void; onDenied: () => void;
}) {
  const navigate = useNavigate();
  const colors = useImpactColors();
  const requests = useCapaChildRequests(reportId, file.taskId);
  const { message } = App.useApp();
  const [evidence, setEvidence] = useState<ImpactEvidence & { id: string }>();
  const [choice, setChoice] = useState<ImpactChoice>();
  const [reason, setReason] = useState("");
  const [saving, setSaving] = useState(false);
  const review = file.review!;
  const currentEvidence = useRef<ReturnType<typeof requests.begin>>();

  async function openEvidence(id: string) {
    currentEvidence.current?.cancel();
    const request = requests.begin();
    currentEvidence.current = request;
    setEvidence(undefined);
    try {
      const detail = await pfmeaImpactClient.readEvidence!(
        reportId, `${file.taskId}/${file.resultId}`, id, request.signal,
      );
      if (!request.current()) return;
      if (detail) setEvidence({ id, ...detail });
      else onDenied();
    } catch {
      if (request.current()) onDenied();
    } finally { request.finish(); }
  }

  async function save() {
    if (!file.resultId || saving || !choice || (choice !== "update" && !reason.trim())) return;
    const request = requests.begin();
    setSaving(true);
    try {
      await saveImpactDecision(reportId, {
        taskId: file.taskId, resultId: file.resultId, choice, reason: reason.trim(), expectedCount: file.decisions.length,
        ...(choice === "resolved" ? { latestVersionId: file.latestVersionId } : {}),
      }, request.signal);
      if (!request.current()) return;
      void message.success("决定已保存");
      onSaved();
    } catch {
      if (!request.current()) return;
      void message.warning("未能确认保存，请重新核对最新依据和决定。");
      onDenied();
    } finally { request.finish(); }
  }

  return <Drawer open onClose={onClose} width="min(680px, 100vw)" title={file.title}>
    <div className="impact-detail" style={colors}>
      <div className="impact-row"><strong>{file.documentNo} · 批准版 {file.approvedVersionLabel}</strong>
        <Tag>{fileStatus(file)}</Tag></div>
      {file.status === "stale" && <Alert type="warning" message="原评估已过期，仅供追溯。"/>}
      <h4>D4 · 已验证根因</h4>
      <p>{file.rootCause}</p>
      {file.verification && <p className="impact-subtle">验证依据 · {file.verification}</p>}
      {review.measures.map((measure, index) => <article key={measure.measureId}>
        <div className="impact-row"><strong>D5 · 已采纳措施 {index + 1}</strong>
          <Tag color="blue">{conclusions[measure.conclusion]}</Tag></div>
        <p>{measure.text}</p>
        <div className="impact-compare">
          <section><strong>批准版失效链与控制</strong>
            {measure.currentControls?.length ? measure.currentControls.map((text, i) => <p key={i}>{text}</p>)
              : <p>尚缺可核对的控制记录。</p>}</section>
          <section><strong>{measure.adjustments.length ? "建议调整" : "评估依据"}</strong>
            {measure.adjustments.length ? measure.adjustments.map((text, i) => <p key={i}>{text}</p>)
              : <p>{measure.reason}</p>}</section>
        </div>
        {measure.adjustments.length > 0 && <p><strong>判断依据</strong>　{measure.reason}</p>}
        {measure.inference && <p>推断 · {measure.inference}</p>}
        {measure.gaps.map((text, i) => <p className="impact-notice" key={i}>待核实 · {text}</p>)}
        {approvedExcerpts(file, measure).length > 0 && <details>
          <summary>批准版原文与证据来源</summary>
          {approvedExcerpts(file, measure).map((source, i) => <div key={source.id}>
            <Button type="link" onClick={() => void openEvidence(source.id)}>{file.documentNo} · {file.approvedVersionLabel} · 查看依据 {i + 1}</Button>
            {evidence?.id === source.id && <p>{evidence.text}</p>}
          </div>)}
        </details>}
      </article>)}
      {file.decisions.map((decision, i) => <section className="impact-record" key={i}>
        <strong>{decisions[decision.choice]}</strong>
        <p className="impact-subtle">{decision.by} · {formatDateTime(decision.at)}</p>
        {decision.reason && <p>{decision.reason}</p>}
      </section>)}
      {latest(file) === "update" && <section className="impact-record">
        <h4>正式修订 · {revisions[file.revision ?? "pending"]}</h4>
        {file.revision === "approved" ? <p>请核对 {file.latestVersionLabel} 控制与实际验证记录。批准后仍需确认风险得到处理。</p> :
          <p>由有编辑权限的工程师在 FMEA 中开启修订、更新控制并送审。决定不代替正式审批或 D7 确认。</p>}
        {file.canEdit && (file.status !== "stale" || file.revision === "approved") && <Button onClick={() => navigate(`/fmea/${file.fmeaId}`, {
          state: file.status === "completed" ? { impact: {
            reportId, taskId: file.taskId, resultId: file.resultId, versionId: file.latestVersionId,
          } } : undefined,
        })}>
          {file.revision === "approved" ? "查看新版 FMEA" : "前往 FMEA 修订"}</Button>}
      </section>}
      {(canDecide(file) || file.canResolve) && <section className="impact-record">
        <h4>{file.canResolve ? "核对落实情况" : "是否更新这份 FMEA？"}</h4>
        <Radio.Group value={choice} onChange={e => setChoice(e.target.value)}>
          <Space wrap>{(file.canResolve ? ["resolved"] as const : ["update", "skip", "verify"] as const)
            .map(key => <Radio key={key} value={key}>{decisions[key]}</Radio>)}</Space>
        </Radio.Group>
        <label>{choice ? prompts[choice] : "决策说明"}
          <Input.TextArea value={reason} rows={2} maxLength={500} onChange={e => setReason(e.target.value)} />
        </label>
        <p className="impact-subtle">只记录本次判断，不会自动修改 FMEA 或 8D。</p>
        <Button loading={saving} type="primary" onClick={() => void save()}
          disabled={!choice || (choice !== "update" && !reason.trim()) || (choice === "resolved" && !file.latestVersionId)}>保存决定</Button>
      </section>}
    </div>
  </Drawer>;
}
