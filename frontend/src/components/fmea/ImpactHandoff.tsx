import { useEffect, useState } from "react";
import { Alert, Button } from "antd";
import { useNavigate } from "react-router-dom";

import { getImpactOverview } from "../../api/pfmeaImpact";
import type { FileImpact } from "../../types/fmeaImpact";
import { useCapaChildRequests } from "../capa/useCapaViewRequests";

interface Handoff {
  reportId: string;
  taskId: string;
  resultId: string;
  versionId: string;
}

// Navigation carries opaque coordinates only. Never copy 8D material into the
// revision reason, editor state, history or the FMEA graph.
export function ImpactHandoff({ fmeaId, source }: { fmeaId: string; source: Handoff }) {
  const { reportId, taskId, resultId, versionId } = source;
  const navigate = useNavigate();
  const requests = useCapaChildRequests(reportId, [fmeaId, taskId, resultId, versionId]);
  const [entry, setEntry] = useState<{ file: FileImpact; report?: string; owner: typeof requests }>();

  useEffect(() => {
    const request = requests.begin();
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      try {
        const view = await getImpactOverview(reportId, request.signal);
        if (!request.current()) return;
        const file = view?.enabled && view.items?.find(item =>
          item.taskId === taskId && item.resultId === resultId && item.fmeaId === fmeaId &&
          item.latestVersionId === versionId && item.canEdit && item.status === "completed" &&
          item.review?.freshness === "current" && item.decisions[item.decisions.length - 1]?.choice === "update");
        setEntry(file ? { file, report: view.reportNo, owner: requests } : undefined);
        if (!view?.enabled) return;
      } catch {
        if (!request.current()) return;
        setEntry(undefined);
      }
      timer = setTimeout(refresh, 2500);
    }
    void refresh();
    return () => {
      clearTimeout(timer);
      request.cancel();
    };
  }, [requests, reportId, taskId, resultId, versionId, fmeaId]);

  if (!entry || entry.owner !== requests) return null;
  const { file } = entry;
  return <Alert type="info" showIcon message={`8D 修订建议 · ${entry.report} · 基于 ${file.approvedVersionLabel}`}
    action={<Button onClick={() => navigate(`/capa/${reportId}`)}>返回报告核对</Button>}
    description={<details>
      <summary>查看已验证根因、措施及建议。请人工修订并按原流程送审。</summary>
      <p>已验证根因 · {file.rootCause}</p>
      {file.decisions[file.decisions.length - 1]?.reason && <p>修订说明 · {file.decisions[file.decisions.length - 1]?.reason}</p>}
      {file.review?.measures.map(measure => <section key={measure.measureId}>
        <strong>已采纳措施 · {measure.text}</strong>
        {measure.currentControls.map((text, index) => <div key={index}>原控制 · {text}</div>)}
        {measure.adjustments.map((text, index) => <div key={index}>建议调整 · {text}</div>)}
        <p>判断依据 · {measure.reason}</p>
      </section>)}
    </details>} />;
}
