import { useState } from "react";
import { Alert, Button, DatePicker, Descriptions, Form, Input, Modal, Select, Space, Tag, message } from "antd";
import { isAxiosError } from "axios";
import type { Dayjs } from "dayjs";
import { useTranslation } from "react-i18next";
import { recordSCARDelivery, updateSCAR } from "../../api/scar";
import DataCard from "../../components/design/DataCard";
import { useAuthStore } from "../../store/authStore";
import type { SCARDeliveryState, SCARStage, SCARTransitionRequest, SCARUpdate, SupplierSCAR } from "../../types";
import { formalIssuedVersions } from "./issuedVersions";

export const scarStages: SCARStage[] = ["containment", "corrective_plan", "effectiveness"];

const formatDateTime = (value: string) => new Date(value).toLocaleString();
const withOffset = (value: Dayjs) => value.format("YYYY-MM-DDTHH:mm:ssZ");

type IssueForm = Record<SCARStage, Dayjs> & { owner_id: string; handed_over_at: Dayjs; delivery_reference: string };
type DraftForm = { description: string; requested_action: string; manufacturing_site: string; part_revision: string; evidence: string };
type ExtensionForm = { stage: SCARStage; new_due_at: Dayjs; reason: string };
type DeliveryForm = { version: number; state: SCARDeliveryState; reference: string; occurred_at?: Dayjs };
const deliveryStates: SCARDeliveryState[] = ["sent", "failed", "unknown", "received", "manual_handover"];

interface Props {
  scar: SupplierSCAR;
  canApprove: boolean;
  canCreate: boolean;
  pending: boolean;
  onTransition: (request: SCARTransitionRequest) => Promise<boolean>;
  onSaved: (record: SupplierSCAR) => void;
}

export default function SCARIssuancePanel({ scar, canApprove, canCreate, pending, onTransition, onSaved }: Props) {
  const { t } = useTranslation("scar");
  const { t: tc } = useTranslation("common");
  const user = useAuthStore(state => state.user);
  const [issueForm] = Form.useForm<IssueForm>();
  const [draftForm] = Form.useForm<DraftForm>();
  const [extensionForm] = Form.useForm<ExtensionForm>();
  const [approvalForm] = Form.useForm<{ approver_id?: string; reason?: string }>();
  const [deliveryForm] = Form.useForm<DeliveryForm>();
  const [revisionForm] = Form.useForm<{ description: string; requested_action?: string; revision_reason: string }>();
  const [editing, setEditing] = useState(false);
  const [issuing, setIssuing] = useState(false);
  const [extending, setExtending] = useState(false);
  const [saving, setSaving] = useState(false);
  const [recordingDelivery, setRecordingDelivery] = useState(false);
  const [correcting, setCorrecting] = useState(false);
  const [approvalAction, setApprovalAction] = useState<"submit" | "return_draft">();
  const milestones = scar.milestones ?? [];
  const versions = scar.issued_versions ?? [];
  const formal = formalIssuedVersions(scar)[0];
  const contentVersions = versions.filter(version => "origin" in version);
  const draft = scar.status === "draft";
  const awaitingApproval = scar.status === "pending_approval";
  const submissions = scar.draft_submissions ?? [];
  const latestSubmission = submissions[submissions.length - 1];
  const namedApprover = awaitingApproval && latestSubmission?.approver_id === user?.user_id && canApprove;
  const ownerOptions = user ? [{ value: user.user_id, label: user.display_name || user.username }] : [];
  if (scar.drafted_by && scar.drafted_by !== user?.user_id) {
    ownerOptions.push({ value: scar.drafted_by, label: t("issuance.draftAuthor") });
  }

  async function save(fields: SCARUpdate, close: () => void) {
    setSaving(true);
    try {
      onSaved(await updateSCAR(scar.scar_id, fields));
      close();
    } catch (error) {
      const detail: unknown = isAxiosError(error) ? error.response?.data?.detail : undefined;
      message.error(typeof detail === "string" ? detail : tc("messages.operationFailed"));
    } finally {
      setSaving(false);
    }
  }

  async function issue(values: IssueForm) {
    const email = scar.supplier_contact_email;
    if (!email) return;
    const accepted = await onTransition({
      action: "issue", channel: "manual", owner_id: values.owner_id,
      recipient: { supplier_id: scar.supplier_id, email },
      handed_over_at: withOffset(values.handed_over_at), delivery_reference: values.delivery_reference,
      deadlines: {
        containment: withOffset(values.containment), corrective_plan: withOffset(values.corrective_plan),
        effectiveness: withOffset(values.effectiveness),
      },
    });
    if (accepted) setIssuing(false);
  }

  return (
    <DataCard title={t("issuance.title")}>
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        {(draft || awaitingApproval) && (
          <>
            <Alert showIcon message={t(awaitingApproval ? "issuance.awaitingApproval" : "issuance.draftPending")} />
            {draft && latestSubmission?.return_reason && <Alert type="warning" message={latestSubmission.return_reason} />}
            <Descriptions column={2} size="small" bordered>
              <Descriptions.Item label={t("issuance.recipient")}>
                {scar.supplier_contact_name && scar.supplier_contact_email
                  ? `${scar.supplier_contact_name} · ${scar.supplier_contact_email}` : t("issuance.recipientPending")}
              </Descriptions.Item>
              <Descriptions.Item label={t("reply.site")}>{scar.manufacturing_site || "—"}</Descriptions.Item>
              <Descriptions.Item label={t("verification.partRevision")}>{scar.part_revision || "—"}</Descriptions.Item>
              <Descriptions.Item label={t("issuance.sourceInspection")}>{scar.source_id ?? scar.evidence_refs?.join(", ") ?? "—"}</Descriptions.Item>
            </Descriptions>
            <Space>
              {draft && canCreate && <Button onClick={() => setEditing(true)}>{t("issuance.editDraft")}</Button>}
              {draft && canCreate && (!scar.drafted_by || scar.drafted_by === user?.user_id) &&
                <Button onClick={() => setApprovalAction("submit")}>{t("issuance.submitDraft")}</Button>}
              {namedApprover && <Button onClick={() => setApprovalAction("return_draft")}>{t("issuance.returnDraft")}</Button>}
              {(namedApprover || draft && canApprove && !latestSubmission) &&
                <Button type="primary" disabled={!scar.supplier_contact_email} onClick={() => setIssuing(true)}>{t("issuance.issue")}</Button>}
            </Space>
          </>
        )}
        {formal && (
          <Descriptions title={t("issuance.version", { version: formal.version })} bordered size="small" column={2}>
            <Descriptions.Item label={t("issuance.recipient")}>{formal.recipient_name} · {formal.recipient.email}</Descriptions.Item>
            <Descriptions.Item label={t("issuance.owner")}>{formal.owner_name}</Descriptions.Item>
            <Descriptions.Item label={t("issuance.handoverAt")}>{formatDateTime(formal.issued_at)}</Descriptions.Item>
            <Descriptions.Item label={t("issuance.proof")}>{scar.deliveries?.find(item => item.version === formal.version)?.reference ?? "—"}</Descriptions.Item>
          </Descriptions>
        )}
        {scar.issued_date && canApprove && <Space wrap>
          <Button disabled={!scar.supplier_contact_email && !formal} onClick={() => setRecordingDelivery(true)}>{t("issuance.recordDelivery")}</Button>
          {scar.status !== "closed" && <Button onClick={() => setCorrecting(true)}>{t("issuance.correctContent")}</Button>}
        </Space>}
        {contentVersions.length > 0 && <Descriptions title={t("issuance.contentHistory")} size="small" column={1}>
          {contentVersions.map(version => (
            <Descriptions.Item key={version.version} label={t("issuance.version", { version: version.version })}>
              {version.description}{version.revision_reason && ` · ${version.revision_reason}`}
            </Descriptions.Item>
          ))}
        </Descriptions>}
        {!!scar.deliveries?.length && <Descriptions title={t("issuance.deliveryHistory")} size="small" column={1}>
          {scar.deliveries.map(delivery => (
            <Descriptions.Item key={`${delivery.version}:${delivery.state}:${delivery.reference}`}
              label={`${t("issuance.deliveryVersion")} ${delivery.version}`}>
              {t(`issuance.deliveryState.${delivery.state}`)} · {delivery.reference}
              {delivery.received_at && ` · ${formatDateTime(delivery.received_at)}`}
            </Descriptions.Item>
          ))}
        </Descriptions>}
        <Descriptions title={t("issuance.deadlines")} bordered size="small" column={1}>
          {scarStages.map(stage => {
            const row = milestones.find(item => item.name === stage);
            return <Descriptions.Item key={stage} label={t(`issuance.deadline_${stage}`)}>
              {row ? <Space wrap>
                {formatDateTime(row.due_at)}
                <Tag color={row.overdue || row.submission_status === "late" ? "red" : undefined}>
                  {t(`issuance.${row.overdue ? "overdue" : row.submission_status}`)}
                </Tag>
                {row.evidence_pending && <Tag color="gold">{t("issuance.evidencePending")}</Tag>}
                {row.received_at && <span>{t("reply.receivedAt")} {formatDateTime(row.received_at)}</span>}
                {row.source_message_id && <span>{t("reply.sourceMessageId")} {row.source_message_id}</span>}
              </Space> : "—"}
            </Descriptions.Item>;
          })}
        </Descriptions>
        {canApprove && formal && scar.status !== "closed" && milestones.some(stage => !stage.received_at) && (
          <Button onClick={() => setExtending(true)}>{t("issuance.extend")}</Button>
        )}
        {scar.deadline_change_history?.map(change => (
          <div key={`${change.stage}:${change.approved_at}`}>
            {t(`issuance.deadline_${change.stage}`)} {formatDateTime(change.old_due_at)} → {formatDateTime(change.new_due_at)} · {change.reason}
          </div>
        ))}
      </Space>
      <Modal open={recordingDelivery} title={t("issuance.recordDelivery")}
        onCancel={() => setRecordingDelivery(false)} onOk={() => deliveryForm.submit()} confirmLoading={saving} destroyOnHidden>
        <Form form={deliveryForm} layout="vertical" preserve={false} initialValues={{ version: versions[versions.length - 1]?.version ?? 1 }}
          onFinish={async ({ version, state, reference, occurred_at }) => {
            const issued = formalIssuedVersions(scar).find(entry => entry.version === version);
            const recipient = issued?.recipient.email || formal?.recipient.email || scar.supplier_contact_email;
            if (!recipient) return;
            setSaving(true);
            try {
              onSaved(await recordSCARDelivery(scar.scar_id, {
                version, state, reference, recipient, occurred_at: occurred_at ? withOffset(occurred_at) : undefined,
              }));
              setRecordingDelivery(false);
            } catch (error) {
              const detail: unknown = isAxiosError(error) ? error.response?.data?.detail : undefined;
              message.error(typeof detail === "string" ? detail : tc("messages.operationFailed"));
            } finally {
              setSaving(false);
            }
          }}>
          <Form.Item name="version" label={t("issuance.deliveryVersion")} rules={[{ required: true }]}>
            <Select virtual={false} options={(versions.length ? versions.map(entry => entry.version) : [1])
              .map(version => ({ value: version, label: t("issuance.version", { version }) }))} />
          </Form.Item>
          <Form.Item name="state" label={t("issuance.deliveryResult")} rules={[{ required: true }]}>
            <Select options={deliveryStates.map(value => ({ value, label: t(`issuance.deliveryState.${value}`) }))} />
          </Form.Item>
          <Form.Item name="reference" label={t("issuance.deliveryReference")} rules={[{ required: true, whitespace: true }]}><Input /></Form.Item>
          <Form.Item name="occurred_at" label={t("issuance.resultAt")}><DatePicker showTime format="YYYY-MM-DD HH:mm" /></Form.Item>
        </Form>
      </Modal>
      <Modal open={correcting} title={t("issuance.correctContent")} onCancel={() => setCorrecting(false)}
        onOk={() => revisionForm.submit()} confirmLoading={saving} destroyOnHidden>
        <Form form={revisionForm} layout="vertical" preserve={false} initialValues={{
          description: scar.description, requested_action: scar.requested_action || undefined,
        }} onFinish={values => void save(values, () => setCorrecting(false))}>
          <Form.Item name="description" label={t("descriptions.description")} rules={[{ required: true, whitespace: true }]}><Input.TextArea /></Form.Item>
          <Form.Item name="requested_action" label={t("descriptions.requestedAction")}><Input.TextArea /></Form.Item>
          <Form.Item name="revision_reason" label={t("issuance.correctionReason")} rules={[{ required: true, whitespace: true }]}><Input.TextArea /></Form.Item>
        </Form>
      </Modal>
      <Modal open={!!approvalAction} title={t(approvalAction === "submit" ? "issuance.submitDraft" : "issuance.returnDraft")}
        onCancel={() => setApprovalAction(undefined)} onOk={() => approvalForm.submit()} confirmLoading={pending} destroyOnHidden>
        <Form form={approvalForm} layout="vertical" preserve={false} onFinish={async (values) => {
          if (approvalAction && await onTransition({ action: approvalAction, ...values })) setApprovalAction(undefined);
        }}>
          {approvalAction === "submit"
            ? <Form.Item name="approver_id" label={t("issuance.approverId")} rules={[{ required: true, whitespace: true }]}>
              <Input />
            </Form.Item>
            : <Form.Item name="reason" label={t("issuance.draftReturnReason")} rules={[{ required: true, whitespace: true }]}>
              <Input.TextArea maxLength={2000} />
            </Form.Item>}
        </Form>
      </Modal>
      <Modal open={editing} title={t("issuance.editDraft")} onCancel={() => setEditing(false)} onOk={() => draftForm.submit()} okText={t("issuance.saveDraft")} confirmLoading={saving} destroyOnHidden>
        <Form form={draftForm} name="scar-edit-draft" layout="vertical" preserve={false} initialValues={{
          description: scar.description, requested_action: scar.requested_action ?? "",
          manufacturing_site: scar.manufacturing_site ?? "", part_revision: scar.part_revision ?? "",
          evidence: scar.evidence_refs?.join("\n"),
        }} onFinish={({ evidence, ...values }) => save({
          ...values, manufacturing_site: values.manufacturing_site.trim() || undefined,
          part_revision: values.part_revision.trim() || undefined, evidence_refs: (evidence ?? "").split(/\r?\n/).map(ref => ref.trim()).filter(Boolean),
        }, () => setEditing(false))}>
          <Form.Item name="description" label={t("descriptions.description")} rules={[{ required: true, whitespace: true }]}><Input.TextArea /></Form.Item>
          <Form.Item name="requested_action" label={t("descriptions.requestedAction")}><Input.TextArea /></Form.Item>
          <Form.Item name="manufacturing_site" label={t("reply.site")}><Input /></Form.Item>
          <Form.Item name="part_revision" label={t("verification.partRevision")}><Input /></Form.Item>
          <Form.Item name="evidence" label={t("issuance.sourceReferences")}><Input.TextArea /></Form.Item>
        </Form>
      </Modal>
      <Modal open={issuing} title={t("issuance.issue")} onCancel={() => setIssuing(false)} onOk={() => issueForm.submit()} okText={t("issuance.confirmIssue")} confirmLoading={pending}>
        <Form form={issueForm} name="scar-approve-issue" layout="vertical" onFinish={issue}>
          <Form.Item label={t("issuance.recipient")}>{scar.supplier_contact_name} · {scar.supplier_contact_email}</Form.Item>
          <Form.Item name="owner_id" label={t("issuance.owner")} rules={[{ required: true }]}><Select virtual={false} options={ownerOptions} /></Form.Item>
          <Form.Item name="handed_over_at" label={t("issuance.handoverAt")} rules={[{ required: true }]}><DatePicker showTime format="YYYY-MM-DD HH:mm" /></Form.Item>
          {scarStages.map(stage => (
            <Form.Item key={stage} name={stage} label={t(`issuance.deadline_${stage}`)} rules={[{ required: true }]}>
              <DatePicker showTime format="YYYY-MM-DD HH:mm" />
            </Form.Item>
          ))}
          <Form.Item name="delivery_reference" label={t("issuance.proof")} rules={[{ required: true, whitespace: true }]}><Input /></Form.Item>
        </Form>
      </Modal>
      <Modal open={extending} title={t("issuance.extend")} onCancel={() => setExtending(false)} onOk={() => extensionForm.submit()} confirmLoading={saving}>
        <Form form={extensionForm} name="scar-deadline-extension" layout="vertical" onFinish={values => {
          const selected = milestones.find(stage => stage.name === values.stage);
          if (selected) void save({ deadline_change: {
            stage: values.stage, old_due_at: selected.due_at, new_due_at: withOffset(values.new_due_at), reason: values.reason,
          } }, () => setExtending(false));
        }}>
          <Form.Item name="stage" label={t("issuance.deadlines")} rules={[{ required: true }]}><Select virtual={false} options={milestones.filter(stage => !stage.received_at).map(stage => ({ value: stage.name, label: t(`issuance.deadline_${stage.name}`) }))} /></Form.Item>
          <Form.Item name="new_due_at" label={t("issuance.newDeadline")} rules={[{ required: true }]}><DatePicker showTime format="YYYY-MM-DD HH:mm" /></Form.Item>
          <Form.Item name="reason" label={t("issuance.extensionReason")} rules={[{ required: true, whitespace: true }]}><Input.TextArea /></Form.Item>
        </Form>
      </Modal>
    </DataCard>
  );
}
