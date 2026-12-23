import { useState } from "react";
import { App, Button, DatePicker, Descriptions, Form, Input, Modal, Select, Space, Table } from "antd";
import type { Dayjs } from "dayjs";
import { useTranslation } from "react-i18next";
import { closeComplaint, recordComplaintEvidence, recordComplaintReceipt, recordComplaintReply } from "../../api/customerQuality";
import { DataCard } from "../../components/design";
import type { ComplaintDeliveryStatus, ComplaintEvidenceInput, ComplaintReply, ComplaintReplyInput, CustomerComplaintDetail } from "../../types";

type Action = "reply" | "receipt" | "evidence" | "close";
interface EvidenceForm {
  stage: ComplaintReplyInput["stage"];
  text: string;
  report_reference?: string;
  delivery_status: ComplaintDeliveryStatus;
  delivery_reference?: string;
  delivered_at?: Dayjs;
  kind: ComplaintEvidenceInput["kind"];
  status: ComplaintEvidenceInput["status"];
  reference: string;
  reason: string;
  version?: number;
  disposition_status: "completed" | "not_required";
  disposition_refs: string[];
  correction_status: "verified" | "not_required";
  correction_reference: string;
  closure_basis: string;
}

const evidenceStatuses = {
  disposition: ["completed", "not_required"],
  corrective_evidence: ["verified", "not_required"],
  customer_confirmation: ["accepted", "rejected"],
};

export default function ComplaintEvidencePanel({ complaint, canEdit, canApprove, reload }: {
  complaint: CustomerComplaintDetail;
  canEdit: boolean;
  canApprove: boolean;
  reload: () => Promise<void>;
}) {
  const { t } = useTranslation("customerQuality");
  const { t: common } = useTranslation("common");
  const { message } = App.useApp();
  const [form] = Form.useForm<EvidenceForm>();
  const [action, setAction] = useState<Action | null>(null);
  const [saving, setSaving] = useState(false);
  const [requestKey, setRequestKey] = useState("");
  const deliveryStatus = Form.useWatch("delivery_status", form);
  const evidenceKind = Form.useWatch("kind", form);
  const replies = complaint.reply_history;
  const finalReply = [...replies].reverse().find(reply => reply.stage === "final");
  const delivered = finalReply?.delivery_status === "delivered" && !!finalReply.delivered_at;
  const open = !["closed", "cancelled"].includes(complaint.status);
  const required = [{ required: true, whitespace: true }];

  function show(next: Action) {
    form.resetFields();
    setRequestKey(crypto.randomUUID());
    setAction(next);
  }

  async function submit(values: EvidenceForm) {
    if (!action || saving) return;
    const id = complaint.complaint_id;
    const delivery = {
      delivery_status: values.delivery_status,
      delivery_reference: values.delivery_reference,
      delivered_at: values.delivered_at?.toISOString(),
    };
    setSaving(true);
    try {
      if (action === "reply") {
        await recordComplaintReply(id, {
          ...delivery, stage: values.stage, text: values.text, report_reference: values.report_reference,
          recipient_customer_id: complaint.customer_id,
        }, requestKey);
      } else if (action === "receipt" && values.version) {
        await recordComplaintReceipt(id, { ...delivery, version: values.version });
      } else if (action === "evidence") {
        await recordComplaintEvidence(id, {
          kind: values.kind, status: values.status, reference: values.reference,
          reason: values.reason, reply_version: values.version,
        });
      } else if (action === "close" && finalReply && delivered) {
        const confirmation = [...complaint.closure_evidence].reverse().find(evidence =>
          evidence.kind === "customer_confirmation" && evidence.reply_version === finalReply.version);
        await closeComplaint(id, {
          final_reply: { version: finalReply.version, delivery_status: "delivered",
            delivery_reference: finalReply.delivery_reference, delivered_at: finalReply.delivered_at },
          disposition: { status: values.disposition_status, references: values.disposition_refs },
          corrective_evidence: { status: values.correction_status, reference: values.correction_reference },
          customer_confirmation: confirmation?.status === "accepted"
            ? { status: "accepted", reference: confirmation.reference, reply_version: finalReply.version }
            : { status: "not_required", reference: complaint.customer_confirmation_policy ?? undefined },
          closure_basis: values.closure_basis,
        });
      }
      setAction(null);
      await reload();
      message.success(common("messages.saveSuccess", "已保存"));
    } catch (failure) {
      const detail: unknown = (failure as { response?: { data?: { detail?: unknown } } }).response?.data?.detail;
      message.error(typeof detail === "string" ? detail : common("messages.operationFailed", "操作失败"));
    } finally {
      setSaving(false);
    }
  }

  const deliveryChoices = action === "receipt" ? ["sent", "delivered", "returned_mail", "delivery_unknown"]
    : canApprove ? ["draft", "sent", "delivered", "returned_mail", "delivery_unknown"] : ["draft"];
  const showDelivery = action === "reply" || action === "receipt";
  const versionOptions = (action === "evidence" ? replies.filter(reply => reply.stage === "final" && reply.delivery_status === "delivered") : replies)
    .map(reply => ({ value: reply.version, label: `V${reply.version} ${t(`evidence.stages.${reply.stage}`)}` }));
  return <DataCard title={t("evidence.title")}>
    {(complaint.customer_site || complaint.customer_case_no || complaint.product_revision || complaint.sources.length > 0) && (
      <Descriptions size="small" bordered column={{ xs: 1, sm: 1, md: 1, lg: 2, xl: 2, xxl: 2 }}>
        <Descriptions.Item label={t("evidence.site")}>{complaint.customer_site || "—"}</Descriptions.Item>
        <Descriptions.Item label={t("evidence.customerCase")}>{complaint.customer_case_no || "—"}</Descriptions.Item>
        <Descriptions.Item label={t("evidence.partRevision")}>{complaint.product_revision || "—"}</Descriptions.Item>
        <Descriptions.Item label={t("evidence.sourceReference")}>
          {complaint.sources.map(source => source.reference).join("、") || "—"}
        </Descriptions.Item>
      </Descriptions>
    )}
    {open && canEdit && <Space wrap style={{ margin: "12px 0" }}>
      <Button onClick={() => show("reply")}>{t("evidence.reply")}</Button>
      {canApprove && <>
        <Button disabled={!replies.length} onClick={() => show("receipt")}>{t("evidence.receipt")}</Button>
        <Button onClick={() => show("evidence")}>{t("evidence.evidence")}</Button>
        {complaint.status === "responded" && <Button type="primary" disabled={!delivered}
          onClick={() => show("close")}>{common("actions.close", "关闭")}</Button>}
      </>}
    </Space>}
    {!!replies.length && <Table<ComplaintReply> size="small" rowKey="reply_id" dataSource={replies} pagination={false}
      expandable={{ expandedRowRender: reply => <div style={{ whiteSpace: "pre-wrap" }}>{reply.text}</div> }} columns={[
        { title: t("evidence.version"), render: (_, reply) => `V${reply.version} ${t(`evidence.stages.${reply.stage}`)}` },
        { title: t("evidence.deliveryStatus"), render: (_, reply) => t(`evidence.statuses.${reply.delivery_status}`) },
        { title: t("evidence.deliveryRef"), dataIndex: "delivery_reference" },
        { title: t("evidence.deliveredAt"), render: (_, reply) => reply.delivered_at ? new Date(reply.delivered_at).toLocaleString() : "—" },
      ]} />}
    {!!complaint.closure_evidence.length && <Table size="small" rowKey="evidence_id" dataSource={complaint.closure_evidence}
      pagination={false} columns={[
        { title: t("evidence.kind"), render: (_, evidence) => t(`evidence.kinds.${evidence.kind}`) },
        { title: t("evidence.result"), render: (_, evidence) => t(`evidence.statuses.${evidence.status}`) },
        { title: t("evidence.reference"), dataIndex: "reference" },
        { title: t("evidence.reason"), dataIndex: "reason" },
      ]} />}
    {complaint.closure_history.map(closure => <Descriptions size="small" key={closure.closed_at}>
      <Descriptions.Item label={t("evidence.closureBasis")}>{closure.closure_basis}</Descriptions.Item>
    </Descriptions>)}
    <Modal open={action !== null} title={action ? t(`evidence.${action}`) : ""} onOk={() => form.submit()}
      onCancel={() => setAction(null)} confirmLoading={saving} destroyOnHidden
      okText={action === "close" ? t("evidence.confirmClose") : common("actions.confirm", "确认")}>
      <Form form={form} layout="vertical" onFinish={submit} initialValues={{ stage: "final",
        delivery_status: action === "receipt" ? "delivered" : "draft", kind: "disposition",
        disposition_status: "completed", correction_status: "verified" }}>
        {action === "reply" && <>
          <Form.Item name="stage" label={t("evidence.stage")} rules={[{ required: true }]}>
            <Select options={["acknowledgement", "preliminary", "final"].map(value => ({ value, label: t(`evidence.stages.${value}`) }))} />
          </Form.Item>
          <Form.Item name="text" label={t("evidence.replyText")} rules={required}><Input.TextArea maxLength={2000} /></Form.Item>
          <Form.Item name="report_reference" label={t("evidence.reportReference")}><Input maxLength={200} /></Form.Item>
        </>}
        {showDelivery && <Form.Item name="delivery_status" label={t("evidence.deliveryStatus")} rules={[{ required: true }]}>
          <Select options={deliveryChoices.map(value => ({ value, label: t(`evidence.statuses.${value}`) }))} />
        </Form.Item>}
        {showDelivery && deliveryStatus !== "draft" && <Form.Item name="delivery_reference" label={t("evidence.deliveryRef")}
          rules={required} preserve={false}><Input maxLength={200} /></Form.Item>}
        {showDelivery && deliveryStatus === "delivered" && <Form.Item name="delivered_at" label={t("evidence.deliveredAt")}
          rules={[{ required: true }]} preserve={false}><DatePicker showTime /></Form.Item>}
        {action === "evidence" && <>
          <Form.Item name="kind" label={t("evidence.kind")} rules={[{ required: true }]}>
            <Select onChange={() => form.resetFields(["status", "version"])} options={Object.keys(evidenceStatuses).map(value => ({ value, label: t(`evidence.kinds.${value}`) }))} />
          </Form.Item>
          <Form.Item name="status" label={t("evidence.result")} rules={[{ required: true }]}>
            <Select options={(evidenceStatuses[evidenceKind] ?? []).map(value => ({ value, label: t(`evidence.statuses.${value}`) }))} />
          </Form.Item>
          <Form.Item name="reference" label={t("evidence.reference")} rules={required}><Input maxLength={200} /></Form.Item>
          <Form.Item name="reason" label={t("evidence.reason")} rules={required}><Input.TextArea maxLength={2000} /></Form.Item>
        </>}
        {(action === "receipt" || action === "evidence" && evidenceKind === "customer_confirmation") && (
          <Form.Item name="version" label={t("evidence.version")} rules={[{ required: true }]} preserve={false}>
            <Select options={versionOptions} />
          </Form.Item>
        )}
        {action === "close" && <>
          <Form.Item name="disposition_status" label={t("evidence.kinds.disposition")} rules={[{ required: true }]}>
            <Select options={["completed", "not_required"].map(value => ({ value, label: t(`evidence.statuses.${value}`) }))} />
          </Form.Item>
          <Form.Item name="disposition_refs" label={t("evidence.dispositionRefs")} rules={[{ required: true }]}>
            <Select virtual={false} mode="tags" options={complaint.closure_evidence.filter(item => item.kind === "disposition")
              .map(item => ({ value: item.reference, label: item.reference }))} />
          </Form.Item>
          <Form.Item name="correction_status" label={t("evidence.kinds.corrective_evidence")} rules={[{ required: true }]}>
            <Select options={["verified", "not_required"].map(value => ({ value, label: t(`evidence.statuses.${value}`) }))} />
          </Form.Item>
          <Form.Item name="correction_reference" label={t("evidence.correctionRef")} rules={required}><Input maxLength={200} /></Form.Item>
          <Form.Item name="closure_basis" label={t("evidence.closureBasis")} rules={required}><Input.TextArea maxLength={2000} /></Form.Item>
        </>}
      </Form>
    </Modal>
  </DataCard>;
}
