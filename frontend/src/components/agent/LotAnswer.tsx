import { useLayoutEffect, useRef, useState } from "react";
import { Button, Space, theme, Typography } from "antd";
import { checkLot, type LotContext, type LotInvestigation } from "../../api/agentAssistant";
import type { QAResponse } from "../../api/search";
import { registerCapaRequest } from "../../api/capaRequestOwnership";
import { useCapaCredentialIdentity } from "../capa/useCapaViewRequests";
import ProductionEvidence from "../../pages/erp/ProductionEvidence";
import IqcEvidenceLauncher from "./IqcEvidenceLauncher";
import { useAgentTaskContext } from "./AgentTaskContext";

const records = new Map([
  ["iqc", "/iqc/inspections"], ["supplier", "/suppliers"], ["capa", "/capa"],
  ["fmea", "/fmea"], ["control_plan", "/control-plans"],
]);

interface Props {
  answer: QAResponse;
  panel: LotInvestigation;
  reportId?: string;
  pageKey?: string;
  onAsk: (question: string, context: LotContext) => void;
  onExpire: (receipt: string) => void;
}

export default function LotAnswer({ answer, panel, reportId, pageKey, onAsk, onExpire }: Props) {
  const { token } = theme.useToken();
  const credential = useCapaCredentialIdentity();
  const tasks = useAgentTaskContext();
  const [review, setReview] = useState<string>();
  const current = useRef(credential.current);
  useLayoutEffect(() => { current.current = credential.current; });
  const [checkedPage, setCheckedPage] = useState<string | undefined | null>(pageKey);
  const { receipt } = panel;

  useLayoutEffect(() => {
    if (tasks?.open) {
      setCheckedPage(null);
      setReview(undefined);
      return;
    }
    const controller = new AbortController();
    const owns = () => !controller.signal.aborted && current.current();
    registerCapaRequest(controller.signal, owns);
    let checking = false;
    async function verify() {
      if (checking || !owns()) return;
      checking = true;
      try {
        await checkLot(receipt, controller.signal, reportId);
        if (owns()) setCheckedPage(pageKey);
      } catch {
        if (owns()) onExpire(receipt);
      } finally {
        checking = false;
      }
    }
    if (pageKey !== checkedPage) void verify();
    const timer = window.setInterval(verify, 15000);
    window.addEventListener("focus", verify);
    return () => {
      controller.abort();
      window.clearInterval(timer);
      window.removeEventListener("focus", verify);
    };
  }, [checkedPage, onExpire, pageKey, receipt, reportId, tasks?.open]);

  if (tasks?.open || checkedPage !== pageKey) return <div role="status">正在核对调查依据…</div>;
  const context = { lot_receipt: receipt };
  return (
    <div style={{ display: "grid", gap: 10, minWidth: 0 }}>
      <Typography.Text strong>{panel.choices.length ? "选择检验单" : "已有数据 · 只读调查"}</Typography.Text>
      <div style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{answer.answer}</div>
      {panel.production && <details>
        <summary style={{ cursor: "pointer", fontWeight: 500 }}>查看生产追溯与来源</summary>
        <ProductionEvidence trace={panel.production} />
      </details>}
      {panel.choices.map(choice => (
        <Button key={choice.inspection_id} style={{ height: "auto", whiteSpace: "normal", textAlign: "left" }}
          onClick={() => onAsk("调查所选检验单", { ...context, lot_choice: choice.inspection_id })}>
          {choice.label}
        </Button>
      ))}
      {answer.sources.map((source, index) => {
        const path = records.get(source.entity_type);
        return (
          <details key={source.entity_id} open={index === 0}
            style={{ borderInlineStart: "2px solid " + token.colorPrimaryBorder, paddingInlineStart: 10 }}>
            <summary style={{ cursor: "pointer", fontWeight: 500 }}>{source.document_no}</summary>
            <div>{source.chunk_text}</div>
            {path && (
              <Typography.Link href={path + "/" + encodeURIComponent(source.entity_id)}
                target="_blank" rel="noopener noreferrer">查看原单 · {source.document_no}</Typography.Link>
            )}
          </details>
        );
      })}
      {panel.unknown.length > 0 && <div><Typography.Text strong>尚未确定</Typography.Text>
        {panel.unknown.map(text => <div key={text}>{text}</div>)}</div>}
      {panel.checks.length > 0 && <div><Typography.Text strong>建议验证</Typography.Text>
        <ol style={{ paddingInlineStart: 20, margin: 0 }}>{panel.checks.map(text => <li key={text}>{text}</li>)}</ol></div>}
      <Space wrap>{panel.followups.map(question => (
        <Button size="small" key={question} onClick={() => onAsk(question, context)}>{question}</Button>
      ))}</Space>
      {tasks?.available && tasks.canStart && panel.inspection_id && panel.linked_report_id && (
        <div>
          <Button aria-expanded={review === receipt} onClick={() => setReview(review === receipt ? undefined : receipt)}>
            核对关联 8D 的取证范围
          </Button>
          {review === receipt && <IqcEvidenceLauncher reportId={panel.linked_report_id} inspectionId={panel.inspection_id} />}
        </div>
      )}
    </div>
  );
}
