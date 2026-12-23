import { useEffect, useState } from "react";
import type { ReactNode } from "react";
import { useParams, useNavigate } from "react-router-dom";
import { Button, DatePicker, Descriptions, Form, Input, Modal, Select, Space, message, Spin } from "antd";
import { isAxiosError } from "axios";
import type { Dayjs } from "dayjs";
import { useTranslation } from "react-i18next";
import { downloadSCARReport, getSCAR, transitionSCAR, linkCAPA } from "../../api/scar";
import { createCAPA, getCAPA } from "../../api/capa";
import { STATUS_LABELS, SOURCE_LABELS } from "./SCARListPage";
import type { SCARTransitionRequest, SupplierSCAR } from "../../types";
import PageShell from "../../components/design/PageShell";
import DataCard from "../../components/design/DataCard";
import StatusBadge from "../../components/design/StatusBadge";
import { usePermission } from "../../hooks/usePermission";
import { useAuthStore } from "../../store/authStore";
import SCARVerificationPanel from "./SCARVerificationPanel";
import SCARIssuancePanel from "./SCARIssuancePanel";
import SCARContainmentPanel from "./SCARContainmentPanel";
import SCARCloseoutPanel from "./SCARCloseoutPanel";
import { formalIssuedVersions } from "./issuedVersions";

interface ReplyForm {
  supplier_response: string;
  supplier_responder: string;
  manufacturing_site: string;
  received_at: Dayjs;
  channel: string;
  source_message_id: string;
  evidence_refs: string;
}

interface ReturnForm {
  reason: string;
  resubmission_due_at: Dayjs;
  responsible_user_id: string;
}

const formatDateTime = (value: string) => new Date(value).toLocaleString();

const statusVariant = (s: string): string => {
  if (["verified", "closed"].includes(s)) return "success";
  if (["responded", "in_progress"].includes(s)) return "warning";
  return "info";
};

export default function SCARDetailPage() {
  const { t } = useTranslation("scar");
  const { t: tc } = useTranslation("common");
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const { canView, canCreate, canEdit, canApprove } = usePermission();
  const user = useAuthStore(state => state.user);
  const [scar, setScar] = useState<SupplierSCAR | null>(null);
  const [loading, setLoading] = useState(true);
  const [transitioning, setTransitioning] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [respondModalOpen, setRespondModalOpen] = useState(false);
  const [recordEffectiveness, setRecordEffectiveness] = useState(false);
  const [recordLegacyContainment, setRecordLegacyContainment] = useState(false);
  const [returnModalOpen, setReturnModalOpen] = useState(false);
  const [closeModalOpen, setCloseModalOpen] = useState(false);
  const [reopenModalOpen, setReopenModalOpen] = useState(false);
  const [capaModalOpen, setCapaModalOpen] = useState(false);
  const [resolutionText, setResolutionText] = useState("");
  const [monitoringPlan, setMonitoringPlan] = useState("");
  const [reopenReason, setReopenReason] = useState("");
  const [capaInfo, setCapaInfo] = useState<{ document_no: string; status: string } | null>(null);
  const [replyForm] = Form.useForm<ReplyForm>();
  const [returnForm] = Form.useForm<ReturnForm>();
  const replies = scar?.reply_versions ?? [];
  const latestReply = replies[replies.length - 1];

  const load = async () => {
    if (!id) return;
    setLoading(true);
    try {
      const data = await getSCAR(id);
      setScar(data);
      if (data.capa_ref_id) {
        try {
          const capa = await getCAPA(data.capa_ref_id);
          setCapaInfo({ document_no: capa.document_no, status: capa.status });
        } catch {
          setCapaInfo(null);
        }
      }
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { load(); // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);

  const doTransition = async (request: SCARTransitionRequest) => {
    if (!id || transitioning) return false;
    setTransitioning(true);
    try {
      setScar(await transitionSCAR(id, request));
      message.success(t("messages.statusUpdated", "状态更新成功"));
      return true;
    } catch (error) {
      const detail: unknown = isAxiosError(error) ? error.response?.data?.detail : undefined;
      message.error(typeof detail === "string" ? detail : tc("messages.operationFailed"));
      return false;
    } finally {
      setTransitioning(false);
    }
  };

  const handleRespond = async (values: ReplyForm) => {
    const accepted = await doTransition({
      ...values,
      action: recordEffectiveness ? "record_effectiveness_submission" : "respond",
      reply_version: recordEffectiveness ? latestReply?.version : undefined,
      replaces_reply_version: recordEffectiveness ? undefined : latestReply?.version,
      stage: recordEffectiveness ? undefined : recordLegacyContainment || scar?.milestones?.find(stage => !stage.received_at)?.name === "containment" ? "containment"
        : scar?.milestones?.length ? "corrective_plan" : undefined,
      received_at: values.received_at.toISOString(),
      evidence_refs: values.evidence_refs.split(/\r?\n/).map(ref => ref.trim()).filter(Boolean),
    });
    if (accepted) {
      setRespondModalOpen(false);
      replyForm.resetFields();
    }
  };

  const handleReturn = async (values: ReturnForm) => {
    const accepted = await doTransition({
      ...values,
      action: "reject",
      reply_version: latestReply?.version,
      resubmission_due_at: values.resubmission_due_at.toISOString(),
    });
    if (accepted) {
      setReturnModalOpen(false);
      returnForm.resetFields();
    }
  };

  const handleClose = async () => {
    if (!resolutionText.trim()) { message.warning(t("messages.enterResolution", "请输入解决摘要")); return; }
    const formal = !!formalIssuedVersions(scar).length;
    if (formal && !monitoringPlan.trim()) { message.warning(t("closeout.monitoringRequired")); return; }
    if (await doTransition({
      action: "close", resolution_summary: resolutionText,
      monitoring_plan: formal ? monitoringPlan : undefined,
      reply_version: formal ? latestReply?.version : undefined,
      verification_plan_version: formal ? scar?.verification_plan?.version : undefined,
    })) {
      setCloseModalOpen(false);
      setResolutionText("");
      setMonitoringPlan("");
    }
  };

  const handleReopen = async () => {
    if (!scar?.closure || !reopenReason.trim()) { message.warning(t("closeout.reopenReason")); return; }
    if (await doTransition({ action: "reopen", reason: reopenReason, prior_closure_version: scar.closure.version })) {
      setReopenModalOpen(false);
      setReopenReason("");
    }
  };

  const handleCreateCAPA = async () => {
    if (!id || !scar) return;
    const now = new Date();
    const seq = `${now.getFullYear()}${String(now.getMonth() + 1).padStart(2, "0")}${String(now.getDate()).padStart(2, "0")}${String(now.getHours()).padStart(2, "0")}${String(now.getMinutes()).padStart(2, "0")}${String(now.getSeconds()).padStart(2, "0")}`;
    const capa = await createCAPA({
      title: `${scar.scar_no} — ${scar.description.slice(0, 50)}`,
      document_no: `8D-${seq}`,
      severity: t("severity.normal", "一般"),
      due_date: scar.due_date || undefined,
      product_line_code: scar.product_line_code || "DC-DC-100",
    });
    await linkCAPA(id, { capa_ref_id: capa.report_id });
    message.success(t("messages.capaLinked", "CAPA 创建并关联成功"));
    setCapaModalOpen(false);
    load();
  };

  if (loading || !scar) {
    return <div style={{ textAlign: "center", padding: 100 }}><Spin size="large" /></div>;
  }

  const actionButtons = () => {
    const btns: ReactNode[] = [];
    if (formalIssuedVersions(scar).length && (scar.status !== "closed" || scar.closure)) {
      btns.push(<Button key="report" loading={downloading} onClick={async () => {
        setDownloading(true);
        try {
          await downloadSCARReport(scar.scar_id, scar.scar_no);
        } catch (error) {
          let detail = t("closeout.reportError");
          const body = isAxiosError(error) ? error.response?.data : undefined;
          if (body instanceof Blob) {
            const responseText = await body.text();
            try {
              const parsed: { detail?: unknown } = JSON.parse(responseText);
              if (typeof parsed.detail === "string") detail = parsed.detail;
            } catch { /* download response did not include an API error */ }
          }
          message.error(detail);
        } finally {
          setDownloading(false);
        }
      }}>{t("closeout.downloadReport")}</Button>);
    }
    if (scar.status === "open" && canCreate("scar")) {
      btns.push(<Button key="start" type="primary" loading={transitioning} onClick={() => doTransition({ action: "start" })}>{t("actions.start", "开始处理")}</Button>);
    }
    if (scar.status === "in_progress" && canCreate("scar")) {
      btns.push(<Button key="respond" type="primary" onClick={() => { setRecordLegacyContainment(false); setRecordEffectiveness(false); setRespondModalOpen(true); }}>{t("actions.respond", "提交回复")}</Button>);
    }
    if (scar.status === "responded" && formalIssuedVersions(scar).length && latestReply && canCreate("scar")
      && scar.milestones?.find(stage => stage.name === "effectiveness")?.reply_version !== latestReply.version) {
      btns.push(<Button key="record-effectiveness" onClick={() => { setRecordEffectiveness(true); setRespondModalOpen(true); }}>{t("issuance.recordEffectiveness")}</Button>);
    }
    if (scar.status === "responded" && canApprove("scar") && latestReply) {
      btns.push(<Button key="reject" danger onClick={() => setReturnModalOpen(true)}>{t("actions.reject", "退回")}</Button>);
    }
    if (scar.status === "verified" && canApprove("scar")) {
      btns.push(<Button key="close" type="primary" onClick={() => setCloseModalOpen(true)}>{t("actions.close", "关闭")}</Button>);
      btns.push(<Button key="reopen" loading={transitioning} onClick={() => doTransition({ action: "reopen" })}>{t("actions.reopen", "重新打开")}</Button>);
    }
    if (scar.status === "closed" && scar.closure && canApprove("scar")) {
      btns.push(<Button key="reopen-formal" onClick={() => setReopenModalOpen(true)}>{t("actions.reopen", "重新打开")}</Button>);
    }
    return btns;
  };

  const responsibleOptions = [];
  if (user) responsibleOptions.push({ value: user.user_id, label: user.display_name || user.username });
  if (latestReply?.recorded_by && latestReply.recorded_by_name && latestReply.recorded_by !== user?.user_id) {
    responsibleOptions.push({ value: latestReply.recorded_by, label: latestReply.recorded_by_name });
  }

  return (
    <PageShell
      title={
        <Space size={12}>
          {scar.scar_no}
          <StatusBadge status={statusVariant(scar.status)}>{STATUS_LABELS[scar.status]}</StatusBadge>
        </Space>
      }
      subtitle={t("pageTitle.detail", "供应商纠正措施请求详情")}
      actions={<Space>{actionButtons()}</Space>}
    >
      <DataCard title={t("card.scarInfo", "SCAR 信息")}>
        <Descriptions column={{ xs: 1, sm: 1, md: 1, lg: 2, xl: 2, xxl: 2 }} bordered size="small">
          <Descriptions.Item label={t("descriptions.supplier", "供应商")}>{scar.supplier_name || scar.supplier_id}</Descriptions.Item>
          <Descriptions.Item label={t("descriptions.source", "来源")}>{SOURCE_LABELS[scar.source_type] || scar.source_type}</Descriptions.Item>
          {scar.process_scope && <Descriptions.Item label={t("issuance.processScope")}>{scar.process_scope}</Descriptions.Item>}
          {!!scar.sources?.length && <Descriptions.Item label={t("issuance.sourceReferences")} span={{ xs: 1, sm: 1, md: 1, lg: 2 }}>
            <Space direction="vertical" size="small">
              {scar.sources.map(source => <span key={`${source.type}:${source.id}`}>{SOURCE_LABELS[source.type] || source.type} · {source.id}</span>)}
            </Space>
          </Descriptions.Item>}
          <Descriptions.Item label={t("descriptions.productLine", "产品线")}>{scar.product_line_code || "-"}</Descriptions.Item>
          <Descriptions.Item label={t("descriptions.issuedDate", "发出日期")}>{scar.issued_date || "-"}</Descriptions.Item>
          <Descriptions.Item label={t("descriptions.dueDate", "到期日")}>{scar.due_date || "-"}</Descriptions.Item>
          <Descriptions.Item label={t("descriptions.closedDate", "关闭日期")}>{scar.closed_date || "-"}</Descriptions.Item>
          <Descriptions.Item label={t("descriptions.description", "问题描述")} span={{ xs: 1, sm: 1, md: 1, lg: 2 }}>{scar.description}</Descriptions.Item>
          <Descriptions.Item label={t("descriptions.requestedAction", "要求措施")} span={{ xs: 1, sm: 1, md: 1, lg: 2 }}>{scar.requested_action || "-"}</Descriptions.Item>
        </Descriptions>
      </DataCard>

      <SCARIssuancePanel scar={scar} canApprove={canApprove("scar")} canCreate={canCreate("scar")}
        pending={transitioning} onTransition={doTransition} onSaved={setScar} />
      <SCARContainmentPanel scar={scar} canRecord={canCreate("scar")} canViewIQC={canView("iqc")}
        pending={transitioning} onTransition={doTransition} onRecordReply={() => {
          setRecordLegacyContainment(true);
          setRecordEffectiveness(false);
          setRespondModalOpen(true);
        }} />
      <SCARCloseoutPanel scar={scar} ownerOptions={responsibleOptions} canApprove={canApprove("scar")}
        pending={transitioning} onTransition={doTransition} />

      <DataCard title={t("card.supplierResponse", "供应商回复")}>
        {latestReply ? (
          <Space direction="vertical" size="middle" style={{ width: "100%" }}>
            {[...replies].reverse().map(reply => (
              <Descriptions key={reply.version} title={t("reply.version", { version: reply.version })} column={{ xs: 1, sm: 1, md: 1, lg: 2, xl: 2, xxl: 2 }} bordered size="small">
                <Descriptions.Item label={t("reply.content")} span={{ xs: 1, sm: 1, md: 1, lg: 2 }}>
                  <div style={{ whiteSpace: "pre-wrap" }}>{reply.content}</div>
                </Descriptions.Item>
                {reply.provenance === "manual_record" ? (
                  <>
                    <Descriptions.Item label={t("reply.responder")}>{reply.supplier_responder}</Descriptions.Item>
                    <Descriptions.Item label={t("reply.site")}>{reply.manufacturing_site}</Descriptions.Item>
                    <Descriptions.Item label={t("reply.receivedAt")}>{reply.received_at && formatDateTime(reply.received_at)}</Descriptions.Item>
                    <Descriptions.Item label={t("reply.channel")}>{reply.channel}</Descriptions.Item>
                    <Descriptions.Item label={t("reply.sourceMessageId")} span={{ xs: 1, sm: 1, md: 1, lg: 2 }}>{reply.source_message_id}</Descriptions.Item>
                    <Descriptions.Item label={t("reply.evidenceRefs")} span={{ xs: 1, sm: 1, md: 1, lg: 2 }}>
                      {reply.evidence_refs.map(ref => typeof ref === "string" ? ref : ref.file).join("、")}
                    </Descriptions.Item>
                  </>
                ) : (
                  <Descriptions.Item label={t("reply.provenance")} span={{ xs: 1, sm: 1, md: 1, lg: 2 }}>{t(`reply.${reply.provenance}`)}</Descriptions.Item>
                )}
                {reply.recorded_by_name && (
                  <Descriptions.Item label={t("reply.recordedBy")}>{reply.recorded_by_name}</Descriptions.Item>
                )}
                {reply.recorded_at && (
                  <Descriptions.Item label={t("reply.recordedAt")}>{formatDateTime(reply.recorded_at)}</Descriptions.Item>
                )}
                {reply.review_feedback && (
                  <>
                    <Descriptions.Item label={t("reply.returnReason")} span={{ xs: 1, sm: 1, md: 1, lg: 2 }}>{reply.review_feedback.reason}</Descriptions.Item>
                    <Descriptions.Item label={t("reply.resubmissionDueAt")}>{formatDateTime(reply.review_feedback.resubmission_due_at)}</Descriptions.Item>
                    <Descriptions.Item label={t("reply.responsibleUser")}>{reply.review_feedback.responsible_user_name}</Descriptions.Item>
                  </>
                )}
              </Descriptions>
            ))}
          </Space>
        ) : (
          <div style={{ color: "#999" }}>{t("empty.noResponse", "暂无回复")}</div>
        )}
      </DataCard>

      <SCARVerificationPanel scar={scar} canApprove={canApprove("scar")} pending={transitioning} onTransition={doTransition} />

      <DataCard title={t("card.capaLink", "CAPA 关联")}>
        {scar.capa_ref_id && capaInfo ? (
          <Space>
            <span>{t("linked.linked8D", "已关联 8D:")} <strong>{capaInfo.document_no}</strong></span>
            <StatusBadge status={statusVariant(capaInfo.status)}>{capaInfo.status}</StatusBadge>
            <Button type="link" onClick={() => navigate(`/capa/${scar.capa_ref_id}`)}>{tc("actions.view", "查看")}</Button>
          </Space>
        ) : canCreate("scar") && canEdit("capa") ? (
          <Button type="dashed" onClick={() => setCapaModalOpen(true)}>{t("actions.createLinked8D", "创建关联 8D")}</Button>
        ) : (
          <span>{t("empty.notLinked")}</span>
        )}
      </DataCard>

      {scar.resolution_summary && (
        <DataCard title={t("card.resolutionSummary", "解决摘要")}>
          <div style={{ whiteSpace: "pre-wrap" }}>{scar.resolution_summary}</div>
        </DataCard>
      )}

      <Modal title={t(recordEffectiveness ? "issuance.recordEffectiveness" : recordLegacyContainment ? "containment.recordReply" : "modal.submitResponse")} open={respondModalOpen} onCancel={() => setRespondModalOpen(false)} onOk={() => replyForm.submit()} confirmLoading={transitioning}>
        <Form form={replyForm} name="scar-reply" layout="vertical" onFinish={handleRespond}>
          <Form.Item name="supplier_response" label={t("reply.content")} rules={[{ required: true, whitespace: true }]}>
            <Input.TextArea rows={3} />
          </Form.Item>
          <Form.Item name="supplier_responder" label={t("reply.responder")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={500} />
          </Form.Item>
          <Form.Item name="manufacturing_site" label={t("reply.site")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={500} />
          </Form.Item>
          <Form.Item name="received_at" label={t("reply.receivedAt")} rules={[{ required: true }]}>
            <DatePicker showTime format="YYYY-MM-DD HH:mm" />
          </Form.Item>
          <Form.Item name="channel" label={t("reply.channel")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={500} />
          </Form.Item>
          <Form.Item name="source_message_id" label={t("reply.sourceMessageId")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={500} />
          </Form.Item>
          <Form.Item name="evidence_refs" label={t("reply.evidenceRefs")} rules={[{ required: true, whitespace: true }]}>
            <Input.TextArea rows={2} placeholder={t("reply.evidencePlaceholder")} />
          </Form.Item>
        </Form>
      </Modal>

      <Modal title={t("reply.returnTitle")} open={returnModalOpen} onCancel={() => setReturnModalOpen(false)} onOk={() => returnForm.submit()} confirmLoading={transitioning}>
        <Form form={returnForm} name="scar-return" layout="vertical" onFinish={handleReturn}>
          <Form.Item name="reason" label={t("reply.returnReason")} rules={[{ required: true, whitespace: true }]}>
            <Input.TextArea rows={3} maxLength={2000} />
          </Form.Item>
          <Form.Item name="resubmission_due_at" label={t("reply.resubmissionDueAt")} rules={[{ required: true }]}>
            <DatePicker showTime format="YYYY-MM-DD HH:mm" />
          </Form.Item>
          <Form.Item name="responsible_user_id" label={t("reply.responsibleUser")} rules={[{ required: true }]}>
            <Select options={responsibleOptions} virtual={false} />
          </Form.Item>
        </Form>
      </Modal>

      {/* Close Modal */}
      <Modal title={t("modal.closeScar", "关闭 SCAR")} open={closeModalOpen} onCancel={() => setCloseModalOpen(false)} onOk={handleClose} confirmLoading={transitioning}>
        <Space direction="vertical" style={{ width: "100%" }}>
          <Input.TextArea rows={4} value={resolutionText} onChange={(e) => setResolutionText(e.target.value)}
            placeholder={t("placeholder.resolutionSummary", "请输入解决摘要")} />
          {!!formalIssuedVersions(scar).length && <Input.TextArea rows={3} maxLength={500}
            aria-label={t("closeout.monitoringPlan")} placeholder={t("closeout.monitoringPlan")}
            value={monitoringPlan} onChange={event => setMonitoringPlan(event.target.value)} />}
        </Space>
      </Modal>

      <Modal title={t("closeout.reopen")} open={reopenModalOpen} onCancel={() => setReopenModalOpen(false)}
        onOk={handleReopen} confirmLoading={transitioning}>
        <Input.TextArea rows={3} maxLength={500} aria-label={t("closeout.reopenReason")}
          placeholder={t("closeout.reopenReason")} value={reopenReason} onChange={event => setReopenReason(event.target.value)} />
      </Modal>

      {/* Create CAPA Modal */}
      <Modal title={t("modal.createLinked8D", "创建关联 8D")} open={capaModalOpen} onCancel={() => setCapaModalOpen(false)} onOk={handleCreateCAPA} confirmLoading={false}>
        <p>{t("modal.createLinked8DContent", "将基于 SCAR 信息创建新的 8D/CAPA 记录并自动关联。")}</p>
        <p>{t("modal.scarLabel", "SCAR:")} {scar.scar_no}</p>
        <p>{t("modal.descriptionLabel", "描述:")} {scar.description.slice(0, 100)}...</p>
      </Modal>
    </PageShell>
  );
}
