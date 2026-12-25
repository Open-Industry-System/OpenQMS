import { useEffect, useState } from "react";
import type { ReactNode } from "react";
import { useParams, useNavigate } from "react-router-dom";
import { Button, Space, Descriptions, Modal, Input, Select, message, Spin, Table } from "antd";
import { isAxiosError } from "axios";
import { useTranslation } from "react-i18next";
import { getPPAP, updatePPAPElement, transitionPPAP, deletePPAP, downloadCustomerPPAP, downloadPPAPEvidence, uploadPPAPEvidence } from "../../../api/ppap";
import { usePermission } from "../../../hooks/usePermission";
import { usePPAPLabels } from "./PPAPListPage";
import type { PPAPSubmission, PPAPElement, PPAPTransitionRequest } from "../../../types";
import PageShell from "../../../components/design/PageShell";
import DataCard from "../../../components/design/DataCard";
import StatusBadge from "../../../components/design/StatusBadge";
import { evidenceUrl } from "./evidenceUrl";
import PPAPCustomerRecordDialog from "./PPAPCustomerRecordDialog";

const elementStatusVariant = (s: string): string => {
  if (s === "approved") return "success";
  if (s === "in_review") return "warning";
  return "info";
};

const ppapStatusVariant = (s: string): string => {
  if (s === "approved") return "success";
  if (s === "rejected") return "error";
  if (s === "under_review") return "warning";
  return "info";
};

function useElementLabels(t: (key: string) => string) {
  const elementStatusLabels: Record<string, string> = {
    pending: t("elementStatus.pending"),
    in_review: t("elementStatus.inReview"),
    approved: t("elementStatus.approved"),
    not_applicable: t("elementStatus.notApplicable"),
  };

  const elementStatusOptions = [
    { value: "pending", label: t("elementStatus.pending") },
    { value: "in_review", label: t("elementStatus.inReview") },
    { value: "approved", label: t("elementStatus.approved") },
    { value: "not_applicable", label: t("elementStatus.notApplicable") },
  ];

  return { elementStatusLabels, elementStatusOptions };
}

export default function PPAPDetailPage() {
  const { t } = useTranslation("ppap");
  const { t: tc } = useTranslation("common");
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const [ppap, setPpap] = useState<PPAPSubmission | null>(null);
  const [loading, setLoading] = useState(true);
  const [rejectModalOpen, setRejectModalOpen] = useState(false);
  const [rejectReason, setRejectReason] = useState("");
  const [editElementOpen, setEditElementOpen] = useState(false);
  const [editingElement, setEditingElement] = useState<PPAPElement | null>(null);
  const [editStatus, setEditStatus] = useState<string>("pending");
  const [editNotes, setEditNotes] = useState("");
  const [editFileUrl, setEditFileUrl] = useState("");
  const [editDisposition, setEditDisposition] = useState<PPAPElement["disposition"]>(null);
  const [editSourceVersion, setEditSourceVersion] = useState("");
  const [editEvidence, setEditEvidence] = useState<File | null>(null);
  const [downloading, setDownloading] = useState(false);
  const [savingElement, setSavingElement] = useState(false);
  const [customerRecordMode, setCustomerRecordMode] = useState<"submission" | "decision" | null>(null);
  const [savingTransition, setSavingTransition] = useState(false);
  const { canCreate, canApprove } = usePermission();

  const { statusColors, statusLabels, levelLabels } = usePPAPLabels(t);
  const { elementStatusLabels, elementStatusOptions } = useElementLabels(t);

  const load = async () => {
    if (!id) return;
    setLoading(true);
    try {
      const data = await getPPAP(id);
      setPpap(data);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { load(); // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);

  const doTransition = async (
    action: PPAPTransitionRequest["action"], extra?: Omit<PPAPTransitionRequest, "action">,
  ): Promise<boolean> => {
    if (!id || savingTransition) return false;
    setSavingTransition(true);
    try {
      setPpap(await transitionPPAP(id, { action, ...extra }, ppap?.revision));
      message.success(t("message.statusUpdated"));
      return true;
    } catch (failure) {
      const detail: unknown = isAxiosError(failure) ? failure.response?.data?.detail : undefined;
      message.error(typeof detail === "string" ? detail : tc("messages.saveFailed"));
      return false;
    } finally {
      setSavingTransition(false);
    }
  };

  const handleReject = async () => {
    if (!rejectReason.trim()) { message.warning(t("message.enterRejectReason")); return; }
    if (await doTransition("reject", { rejection_reason: rejectReason })) {
      setRejectModalOpen(false);
      setRejectReason("");
    }
  };

  const handleEditElement = (el: PPAPElement) => {
    setEditingElement(el);
    setEditStatus(el.status);
    setEditNotes(el.notes || "");
    setEditFileUrl(el.file_url || "");
    setEditDisposition(el.disposition);
    setEditSourceVersion(el.source_version || "");
    setEditEvidence(null);
    setEditElementOpen(true);
  };

  const handleSaveElement = async () => {
    if (!editingElement || !id || savingElement) return;
    setSavingElement(true);
    try {
      if (editEvidence) await uploadPPAPEvidence(id, editingElement.element_id, editEvidence);
      await updatePPAPElement(id, editingElement.element_id, {
        ...(canApprove("ppap") || editStatus !== "approved" ? { status: editStatus as PPAPElement["status"] } : {}),
        notes: editNotes || null,
        file_url: editFileUrl || null,
        disposition: editDisposition,
        source_version: editSourceVersion || null,
      });
      message.success(t("message.elementUpdated"));
      setEditElementOpen(false);
      load();
    } catch (error) {
      const detail: unknown = isAxiosError(error) ? error.response?.data?.detail : undefined;
      message.error(typeof detail === "string" ? detail : tc("messages.saveFailed"));
    } finally {
      setSavingElement(false);
    }
  };

  const handleCustomerPackage = async () => {
    if (!ppap || downloading) return;
    setDownloading(true);
    try {
      await downloadCustomerPPAP(ppap);
    } catch (error) {
      const response = isAxiosError<Blob>(error) ? error.response?.data : undefined;
      const detail: unknown = await response?.text().then(JSON.parse).catch(() => undefined).then((body) => body?.detail);
      message.error(typeof detail === "string" ? detail : t("package.downloadError"));
    } finally {
      setDownloading(false);
    }
  };

  const handleDelete = async () => {
    if (!id) return;
    Modal.confirm({
      title: t("message.deleteConfirmTitle"),
      content: t("message.deleteConfirmContent"),
      onOk: async () => {
        await deletePPAP(id);
        message.success(t("message.deleted"));
        navigate("/ppap");
      },
    });
  };

  if (loading || !ppap) {
    return <div style={{ textAlign: "center", padding: 100 }}><Spin size="large" /></div>;
  }
  const customerStatus = ppap.customer_decision?.status;
  const customerDecisionLabel = ppap.customer_submission
    ? t(`customer.status.${customerStatus === "not_submitted" || !customerStatus ? "pending" : customerStatus}`)
    : t("package.awaitingCustomer");

  const actionButtons = () => {
    const btns: ReactNode[] = [];
    if (ppap.status === "draft" && canCreate("ppap")) {
      btns.push(<Button key="submit" type="primary" onClick={() => doTransition("submit")}>{t("action.submitForReview")}</Button>);
      btns.push(<Button key="delete" danger onClick={handleDelete}>{tc("actions.delete")}</Button>);
    }
    if (ppap.status === "under_review" && canApprove("ppap")) {
      btns.push(<Button key="approve" type="primary" onClick={() => doTransition("approve")}>{t("action.approve")}</Button>);
      btns.push(<Button key="reject" danger onClick={() => setRejectModalOpen(true)}>{t("action.reject")}</Button>);
    }
    if (ppap.status === "rejected" && canCreate("ppap")) {
      btns.push(<Button key="resubmit" type="primary" onClick={() => doTransition("resubmit")}>{t("action.resubmit")}</Button>);
    }
    if (ppap.status === "approved" && ppap.submission_direction === "outbound" && canApprove("ppap")) {
      btns.push(<Button key="download" type="primary" loading={downloading} onClick={handleCustomerPackage}>{t("package.download")}</Button>);
      if (ppap.manufacturing_site && !ppap.customer_submission) {
        btns.push(<Button key="customer-submit" onClick={() => setCustomerRecordMode("submission")}>{t("customer.registerSubmission")}</Button>);
      } else if (ppap.customer_submission && customerStatus !== "approved" && customerStatus !== "rejected") {
        btns.push(<Button key="customer-decision" onClick={() => setCustomerRecordMode("decision")}>{t("customer.registerDecision")}</Button>);
      }
    }
    return btns;
  };

  const elementColumns = [
    { title: t("elementColumn.no"), dataIndex: "element_no", key: "element_no", width: 60 },
    { title: t("elementColumn.elementName"), dataIndex: "element_name", key: "element_name" },
    {
      title: t("elementColumn.required"),
      dataIndex: "required",
      key: "required",
      width: 80,
      render: (v: boolean) => v ? t("label.required") : <span style={{ color: "#ccc" }}>{t("label.notRequired")}</span>,
    },
    {
      title: t("elementColumn.status"),
      dataIndex: "status",
      key: "status",
      width: 100,
      render: (s: string) => <StatusBadge status={elementStatusVariant(s)}>{elementStatusLabels[s] || s}</StatusBadge>,
    },
    { title: t("elementColumn.reviewer"), dataIndex: "reviewed_by", key: "reviewed_by", width: 100, render: (v: string | null) => v || "-" },
    { title: t("elementColumn.reviewTime"), dataIndex: "reviewed_at", key: "reviewed_at", width: 160, render: (v: string | null) => v ? v.split(".")[0].replace("T", " ") : "-" },
    {
      title: t("elementColumn.file"), key: "file", render: (_: unknown, element: PPAPElement) => {
        const href = evidenceUrl(element.file_url);
        return element.evidence_filename ? (
          <Button type="link" size="small" onClick={() => downloadPPAPEvidence(element).catch(() => message.error(t("package.downloadError")))}>
            {element.evidence_filename}
          </Button>
        ) : href ? <a href={href} target="_blank" rel="noopener noreferrer">{tc("actions.view")}</a> : "-";
      },
    },
    { title: t("package.disposition"), dataIndex: "disposition", render: (v: PPAPElement["disposition"]) => v ? t(`package.${v}`) : "—" },
    { title: t("elementColumn.notes"), dataIndex: "notes", key: "notes", ellipsis: true },
    {
      title: t("elementColumn.action"),
      key: "action",
      width: 80,
      render: (_: unknown, record: PPAPElement) => canCreate("ppap") && ["draft", "under_review"].includes(ppap.status) && (
        <Button type="link" size="small" onClick={() => handleEditElement(record)}>{t("action.editElement")}</Button>
      ),
    },
  ];

  return (
    <PageShell
      title={
        <Space size={12}>
          <span>{ppap.ppap_no}</span>
          <StatusBadge status={ppapStatusVariant(ppap.status)}>{ppap.status === "approved" ? t("package.internallyApproved") : statusLabels[ppap.status]}</StatusBadge>
          {ppap.status === "approved" && ppap.submission_direction === "outbound" && (
            <StatusBadge status={customerStatus === "approved" ? "success" : "warning"}>{customerDecisionLabel}</StatusBadge>
          )}
          <span style={{ color: "#999" }}>{t("label.version", { revision: ppap.revision })}</span>
        </Space>
      }
      subtitle={t("pageTitle.ppapDetailSubtitle")}
      actions={<Space wrap>{actionButtons()}</Space>}
    >
      <DataCard title={t("label.ppapInfo")} style={{ marginBottom: 16 }}>
        <Descriptions column={{ xs: 1, sm: 1, md: 1, lg: 2, xl: 2, xxl: 2 }} bordered size="small">
          <Descriptions.Item label={t("column.supplier")}>{ppap.supplier_name || ppap.supplier_id}</Descriptions.Item>
          <Descriptions.Item label={t("column.partNo")}>{ppap.part_no}</Descriptions.Item>
          <Descriptions.Item label={t("column.partName")}>{ppap.part_name}</Descriptions.Item>
          <Descriptions.Item label={t("column.submissionLevel")}>{levelLabels[ppap.submission_level] || ppap.submission_level}</Descriptions.Item>
          <Descriptions.Item label={t("form.customerName")}>{ppap.customer_name || "-"}</Descriptions.Item>
          <Descriptions.Item label={t("form.productLine")}>{ppap.product_line_code || "-"}</Descriptions.Item>
          {ppap.manufacturing_site && <Descriptions.Item label={t("customer.site")}>{ppap.manufacturing_site}</Descriptions.Item>}
          {ppap.manufacturing_scope && <Descriptions.Item label={t("customer.productionScope")}>
            {[ppap.manufacturing_scope.process, ppap.manufacturing_scope.tool, ...(ppap.manufacturing_scope.cavities ?? [])].filter(Boolean).join(" · ")}
          </Descriptions.Item>}
          {ppap.customer_decision?.receipt_no && <Descriptions.Item label={t("customer.receipt")}>{ppap.customer_decision.receipt_no}</Descriptions.Item>}
          {ppap.submission_direction === "outbound" && <>
            <Descriptions.Item label={t("package.drawingRevision")}>{ppap.drawing_revision || "—"}</Descriptions.Item>
            <Descriptions.Item label={t("package.trialBatch")}>{ppap.trial_batch_no || "—"}</Descriptions.Item>
            <Descriptions.Item label={t("package.customerRequirements")}>{ppap.customer_requirement_version || "—"}</Descriptions.Item>
          </>}
          <Descriptions.Item label={t("label.submissionDate")}>{ppap.submission_date || "-"}</Descriptions.Item>
          <Descriptions.Item label={t("label.notes")} span={{ xs: 1, sm: 1, md: 1, lg: 2 }}>{ppap.notes || "-"}</Descriptions.Item>
        </Descriptions>
      </DataCard>

      {ppap.status === "rejected" && ppap.rejection_reason && (
        <DataCard title={t("label.rejectionReason")} style={{ marginBottom: 16, borderColor: "#ff4d4f" }}>
          <div role="status" style={{ color: "#ff4d4f", whiteSpace: "pre-wrap" }}>{ppap.rejection_reason}</div>
        </DataCard>
      )}

      <DataCard title={t("label.elements")}>
        <Table
          className="qf-table"
          dataSource={ppap.elements}
          columns={elementColumns}
          rowKey="element_id"
          pagination={false}
          size="small"
          rowClassName={(record) => !record.required ? "ppap-row-optional" : ""}
        />
      </DataCard>

      {!!ppap.revision_history?.length && (
        <DataCard title={t("customer.reviewHistory")} style={{ marginTop: 16 }}>
          {ppap.revision_history.map((version) => (
            <section key={version.revision}>
              <strong>{t("label.version", { revision: version.revision })}</strong>
              <p>{version.rejection_reason}</p>
              <ul>
                {version.elements.filter((element) => element.evidence_filename || element.file_url).map((element) => (
                  <li key={element.element_id}>
                    {element.evidence_filename
                      ? <Button type="link" onClick={() => downloadPPAPEvidence(element).catch(() => message.error(t("package.downloadError")))}>
                        {element.evidence_filename}
                      </Button>
                      : <span>{element.element_name} · {element.file_url}</span>}
                  </li>
                ))}
              </ul>
            </section>
          ))}
        </DataCard>
      )}

      <PPAPCustomerRecordDialog document={ppap} mode={customerRecordMode} busy={savingTransition}
        onClose={() => setCustomerRecordMode(null)} onSave={(record) => doTransition(
          customerRecordMode === "submission" ? "register_customer_submission" : "register_customer_decision",
          { customer_decision: record },
        )} />

      {/* Reject Modal */}
      <Modal title={t("modal.rejectTitle")} open={rejectModalOpen} onCancel={() => setRejectModalOpen(false)} onOk={handleReject}
        confirmLoading={savingTransition}>
        <Input.TextArea
          rows={4}
          value={rejectReason}
          onChange={(e) => setRejectReason(e.target.value)}
          placeholder={t("modal.rejectPlaceholder")}
        />
      </Modal>

      {/* Edit Element Modal */}
      <Modal title={t("modal.editElementTitle", { name: editingElement?.element_name || "" })} open={editElementOpen} onCancel={() => setEditElementOpen(false)} onOk={handleSaveElement} confirmLoading={savingElement} destroyOnHidden>
        <div style={{ marginBottom: 16 }}>
          <label>{t("elementColumn.status")}</label>
          <Select
            style={{ width: "100%" }}
            value={editStatus}
            onChange={setEditStatus}
            options={elementStatusOptions.filter(({ value }) => !["approved", "not_applicable"].includes(value) || canApprove("ppap"))}
          />
        </div>
        {ppap.submission_direction === "outbound" && <Space direction="vertical" style={{ width: "100%", marginBottom: 16 }}>
          <label htmlFor="ppap-evidence-disposition">{t("package.disposition")}</label>
          <Select
            id="ppap-evidence-disposition" style={{ width: "100%" }} allowClear value={editDisposition}
            onChange={(value) => setEditDisposition(value ?? null)}
            options={[{ value: "submit", label: t("package.submit") }, { value: "retain", label: t("package.retain") }]}
          />
          <label htmlFor="ppap-evidence-version">{t("package.sourceVersion")}</label>
          <Input id="ppap-evidence-version" value={editSourceVersion} onChange={(e) => setEditSourceVersion(e.target.value)} maxLength={200} />
          <label htmlFor="ppap-evidence-file">{t("package.evidenceFile")}</label>
          <Input id="ppap-evidence-file" type="file" accept=".pdf,.md,.txt" onChange={(e) => setEditEvidence(e.target.files?.[0] ?? null)} />
        </Space>}
        <div style={{ marginBottom: 16 }}>
          <label>{t("label.filePath")}</label>
          <Input value={editFileUrl} onChange={(e) => setEditFileUrl(e.target.value)} placeholder={t("label.filePath")} />
        </div>
        <div>
          <label>{t("label.notes")}</label>
          <Input.TextArea rows={2} value={editNotes} onChange={(e) => setEditNotes(e.target.value)} placeholder={t("label.notes")} />
        </div>
      </Modal>
    </PageShell>
  );
}
