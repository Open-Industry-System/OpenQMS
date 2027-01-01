import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Alert, Button, Empty, List, Modal, Space, Tag } from "antd";
import { Link } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { getTask } from "../../api/agentTasks";
import { listCAPAs } from "../../api/capa";
import { useAgentTaskContext } from "../../components/agent/AgentTaskContext";
import type { InvestigationTask } from "../../components/dashboard/widgets/types";
import { useCapaCredentialIdentity, useCapaViewRequests } from "../../components/capa/useCapaViewRequests";
import type { CAPAListResponse } from "../../types";

// Register a target only after explicit selection from the authorized list.
// The workbench owns it until the drawer closes or the page unmounts.
export function StartInvestigation({ productLine }: { productLine: string | null }) {
  const { t } = useTranslation("dashboard");
  const [page, setPage] = useState(0);
  const [reports, setReports] = useState<CAPAListResponse>();
  const [failed, setFailed] = useState(false);
  const [reportId, setReportId] = useState<string>();
  const tasks = useAgentTaskContext(reportId);
  const start = useRef(false);
  useLayoutEffect(() => {
    if (!reportId || !tasks) return;
    if (start.current && tasks.currentReportId === reportId) {
      start.current = false;
      tasks.beginCreate();
      tasks.setOpen(true);
    } else if (!start.current && (!tasks.open || !tasks.creationReportId)) {
      setReportId(undefined);
    }
  }, [reportId, tasks]);

  useEffect(() => {
    if (!page) return;
    let live = true;
    setFailed(false);
    setReports(undefined);
    listCAPAs({ product_line: productLine || undefined, page, page_size: 8 })
      .then(data => { if (live) setReports(data); })
      .catch(() => { if (live) setFailed(true); });
    return () => { live = false; };
  }, [page, productLine]);

  const close = () => { setPage(0); setReports(undefined); setFailed(false); };
  return <>
    <Button type="primary" onClick={() => { tasks?.beginSelection(); setPage(1); }}>{t("investigate.start")}</Button>
    <Modal open={page > 0} onCancel={close} footer={null} title={t("investigate.choose")} destroyOnHidden>
      {failed ? <Alert type="warning" message={t("workbench.unavailable")} /> :
        <List dataSource={reports?.items} loading={!reports}
          locale={{ emptyText: <Empty description={t("investigate.empty")} /> }}
          pagination={{ current: page, pageSize: 8, total: reports?.total, showSizeChanger: false,
            onChange: setPage, hideOnSinglePage: true, simple: true }}
          rowKey="report_id" renderItem={report => <List.Item>
            <Button className="workbench-report" type="link" onClick={() => {
              start.current = true;
              setReportId(report.report_id);
              close();
            }}>{report.document_no} · {report.title}</Button>
          </List.Item>} />}
    </Modal>
  </>;
}

export function InvestigationRow({ task, onDenied }: {
  task: InvestigationTask;
  onDenied: () => void;
}) {
  const { t } = useTranslation("dashboard");
  const tasks = useAgentTaskContext();
  const { identity, current } = useCapaCredentialIdentity();
  const requests = useCapaViewRequests(JSON.stringify([identity, task.task_id, tasks?.requestEpoch, tasks?.open]), current);
  const [pending, setPending] = useState<"conversation" | "calls">();
  const [failed, setFailed] = useState(false);
  useEffect(() => { setPending(undefined); setFailed(false); }, [requests]);

  async function restore(view: "conversation" | "calls") {
    if (!tasks?.available || pending) return;
    const latest = tasks.beginSelection();
    const request = requests.begin();
    setPending(view);
    setFailed(false);
    try {
      const selected = await getTask(task.task_id, request.signal);
      if (!request.current() || !latest()) return;
      if (selected.task_id !== task.task_id || selected.target_capa_id !== task.source_id) {
        onDenied();
        return;
      }
      tasks.selectTask(selected, view);
    } catch (error) {
      if (!request.current() || !latest()) return;
      const status = (error as { response?: { status?: number } }).response?.status;
      if (status && [401, 403, 404].includes(status)) {
        if (tasks.selectedTask?.task_id === task.task_id) tasks.clearTask();
        onDenied();
      } else setFailed(true);
    } finally {
      if (request.current()) setPending(undefined);
      request.finish();
    }
  }
  const selected = tasks?.selectedTask?.task_id === task.task_id;
  const actionLabel = t(task.relationship === "history"
    ? "investigate.review" : selected ? "investigate.return" : "investigate.resume");
  return <div className="workbench-investigation">
    <div>
      <Space wrap size="small">
        <strong>{task.title}</strong>
        <Tag color={selected ? "blue" : undefined}>{t("investigate." + task.status)}</Tag>
        {selected && <Tag>{t("investigate.current")}</Tag>}
      </Space>
      <div className="workbench-owner">
        {task.owner_name} · {task.factory_name} / {task.product_line_code} · {t("investigate.unscheduled")}
      </div>
      <Space wrap size="middle">
        <Link to={task.record_url}>{task.source_record_no}</Link>
        {task.related_records.map(record =>
          <Link key={record.url} to={record.url}>{record.number}{record.version != null && " · v" + record.version}</Link>)}
      </Space>
    </div>
    <div>
      <div className="workbench-owner" title={task.task_id}>
        {task.task_id.slice(0, 8)} · {new Date(task.updated_at).toLocaleString()}
      </div>
      {task.next_action}
      <div><Space wrap>
        <Button size="small" aria-label={actionLabel} disabled={!!pending} loading={pending === "conversation"}
          onClick={() => void restore("conversation")}>{actionLabel}</Button>
        <Button type="link" size="small" aria-label={t("investigate.calls")} disabled={!!pending} loading={pending === "calls"}
          onClick={() => void restore("calls")}>{t("investigate.calls")}</Button>
      </Space></div>
      {failed && <Alert type="warning" message={t("investigate.failedRead")} />}
    </div>
  </div>;
}
