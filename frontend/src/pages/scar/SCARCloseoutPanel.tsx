import { useState } from "react";
import { Alert, Button, DatePicker, Descriptions, Divider, Form, Input, Modal, Select, Space } from "antd";
import dayjs, { type Dayjs } from "dayjs";
import { useTranslation } from "react-i18next";
import DataCard from "../../components/design/DataCard";
import type { SCARCorrectiveSubmission, SCARTransitionRequest, SupplierSCAR } from "../../types";
import { formalIssuedVersions } from "./issuedVersions";

type ReviewForm = {
  causes: (Omit<SCARCorrectiveSubmission["causes"][number], "evidence_refs"> & { evidence: string })[];
  actions: (Omit<SCARCorrectiveSubmission["actions"][number], "completed_on" | "manufacturing_site"> & { completed_on: Dayjs })[];
  similar_scope_review: string;
};
type Options = { value: string; label: string }[];

interface Props {
  scar: SupplierSCAR;
  ownerOptions: Options;
  canApprove: boolean;
  pending: boolean;
  onTransition: (request: SCARTransitionRequest) => Promise<boolean>;
}

export default function SCARCloseoutPanel({ scar, ownerOptions, canApprove, pending, onTransition }: Props) {
  const { t } = useTranslation("scar");
  const [editing, setEditing] = useState(false);
  if (!formalIssuedVersions(scar).length ||
      (!["responded", "verified", "closed"].includes(scar.status) && !scar.closure_history?.length)) return null;
  const review = scar.corrective_review;
  const latest = scar.reply_versions?.[scar.reply_versions.length - 1];
  return (
    <DataCard title={t("closeout.title")}>
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        {review ? (
          <Descriptions size="small" column={1} bordered>
            <Descriptions.Item label={t("closeout.reviewedBy")}>
              {review.reviewed_by_name} · {new Date(review.reviewed_at).toLocaleString()}
            </Descriptions.Item>
            {review.causes.map(cause => (
              <Descriptions.Item key={cause.cause_id} label={t(`closeout.${cause.kind}`)}>
                {cause.statement} · {cause.evidence_refs.join("，")}
              </Descriptions.Item>
            ))}
            <Descriptions.Item label={t("closeout.actions")}>
              <ul>{review.actions.map((action, index) => <li key={index}>
                {action.description} · {action.completed_on} · {action.evidence_reference} · {action.document_reference}
                {action.document_revision && ` · ${action.document_revision}`}
                {action.document_approval_reference && ` · ${action.document_approval_reference}`}
              </li>)}</ul>
            </Descriptions.Item>
            <Descriptions.Item label={t("closeout.scopeReview")}>{review.similar_scope_review}</Descriptions.Item>
          </Descriptions>
        ) : <Alert type="warning" showIcon message={t("closeout.reviewPending")} />}
        {scar.closure && (
          <Descriptions column={1} bordered size="small">
            <Descriptions.Item label={t("closeout.signedBy")}>
              {[scar.closure.signed_by_name, scar.closure.signed_at ? new Date(scar.closure.signed_at).toLocaleString() : scar.closure.closed_date]
                .filter(Boolean).join(" · ")}
            </Descriptions.Item>
            <Descriptions.Item label={t("closeout.monitoringPlan")}>{scar.closure.monitoring_plan}</Descriptions.Item>
          </Descriptions>
        )}
        {scar.reopen_reason && !scar.closure && (
          <Descriptions column={1} size="small" bordered>
            <Descriptions.Item label={t("closeout.reopenReason")}>{scar.reopen_reason}</Descriptions.Item>
            {scar.closure_history?.map(entry => (
              <Descriptions.Item key={entry.version} label={t("closeout.historical", { version: entry.version })}>
                {[entry.signed_by_name, entry.signed_at ? new Date(entry.signed_at).toLocaleString() : entry.closed_date, entry.resolution_summary]
                  .filter(Boolean).join(" · ")}
              </Descriptions.Item>
            ))}
          </Descriptions>
        )}
        {canApprove && ["responded", "verified"].includes(scar.status) && latest && (
          <Button onClick={() => setEditing(true)}>{t("closeout.review")}</Button>
        )}
      </Space>
      {editing && latest && <CorrectiveReviewDialog ownerOptions={ownerOptions} pending={pending} scar={scar}
        onCancel={() => setEditing(false)} onSave={async (values) => {
          if (!scar.manufacturing_site) return;
          const accepted = await onTransition({
            action: "record_corrective_review", reply_version: latest.version,
            expected_corrective_review_version: review?.version,
            corrective_review: {
              ...values,
              causes: values.causes.map(({ evidence, ...cause }) => ({
                ...cause, evidence_refs: evidence.split(/\r?\n/).map(ref => ref.trim()).filter(Boolean),
              })),
              actions: values.actions.map(action => ({
                ...action, completed_on: action.completed_on.format("YYYY-MM-DD"),
                manufacturing_site: scar.manufacturing_site ?? "",
              })),
            },
          });
          if (accepted) setEditing(false);
        }} />}
    </DataCard>
  );
}

function CorrectiveReviewDialog({ scar, ownerOptions, pending, onCancel, onSave }: {
  scar: SupplierSCAR; ownerOptions: Options; pending: boolean;
  onCancel: () => void; onSave: (values: ReviewForm) => Promise<void>;
}) {
  const { t } = useTranslation("scar");
  const [form] = Form.useForm<ReviewForm>();
  const review = scar.corrective_review;
  const initialCauses = review?.causes.map(cause => ({ ...cause, evidence: cause.evidence_refs.join("\n") })) ?? [
    { cause_id: "occurrence-1", kind: "occurrence" },
    { cause_id: "escape-1", kind: "escape" },
  ];
  const causes = Form.useWatch("causes", form) ?? initialCauses;
  const causeOptions = causes.map(cause => ({
    value: cause.cause_id,
    label: "statement" in cause && cause.statement ? cause.statement : t(`closeout.${cause.kind}`),
  }));
  const initialActions = review?.actions.map(action => ({ ...action, completed_on: dayjs(action.completed_on) }))
    ?? initialCauses.map(cause => ({ cause_id: cause.cause_id }));
  return (
    <Modal open width={720} title={t("closeout.review")} onCancel={onCancel}
      onOk={() => form.submit()} confirmLoading={pending}>
      <Form name="scar-corrective-review" form={form} layout="vertical" onFinish={onSave} initialValues={{
        causes: initialCauses, actions: initialActions, similar_scope_review: review?.similar_scope_review,
      }}>
        <Alert type="info" message={t("closeout.sourceNote")} />
        <Form.List name="causes">{(fields, { add, remove }) => (
          <>
            {fields.map(({ key, name }) => <div key={key}>
              <Divider />
              <Form.Item name={[name, "cause_id"]} hidden><Input /></Form.Item>
              <Form.Item name={[name, "kind"]} label={t("closeout.causeCategory")} rules={[{ required: true }]}>
                <Select virtual={false} options={["occurrence", "escape"].map(value => ({ value, label: t(`closeout.${value}`) }))} />
              </Form.Item>
              <Form.Item name={[name, "statement"]} label={t("closeout.causeStatement")} rules={[{ required: true, whitespace: true }]}>
                <Input maxLength={500} />
              </Form.Item>
              <Form.Item name={[name, "evidence"]} label={t("closeout.causeEvidence")} rules={[{ required: true, whitespace: true }]}>
                <Input.TextArea rows={2} placeholder={t("reply.evidencePlaceholder")} />
              </Form.Item>
              {fields.length > 2 && <Button onClick={() => remove(name)}>{t("closeout.remove")}</Button>}
            </div>)}
            <Button onClick={() => add({ cause_id: crypto.randomUUID() })}>{t("closeout.addCause")}</Button>
          </>
        )}</Form.List>
        <Form.List name="actions">{(fields, { add, remove }) => (
          <>
            {fields.map(({ key, name }) => <div key={key}>
              <Divider />
              <Form.Item name={[name, "cause_id"]} label={t("closeout.linkedCause")} rules={[{ required: true }]}>
                <Select options={causeOptions} virtual={false} />
              </Form.Item>
              <Form.Item name={[name, "description"]} label={t("closeout.implementedAction")} rules={[{ required: true, whitespace: true }]}>
                <Input maxLength={500} />
              </Form.Item>
              <Form.Item name={[name, "owner_id"]} label={t("closeout.owner")} rules={[{ required: true }]}>
                <Select options={ownerOptions} virtual={false} />
              </Form.Item>
              <Form.Item name={[name, "completed_on"]} label={t("closeout.completedOn")} rules={[{ required: true }]}>
                <DatePicker />
              </Form.Item>
              <Form.Item name={[name, "evidence_reference"]} label={t("closeout.implementationEvidence")} rules={[{ required: true, whitespace: true }]}>
                <Input maxLength={500} />
              </Form.Item>
              <Form.Item name={[name, "document_decision"]} label={t("closeout.documentDecision")} rules={[{ required: true }]}>
                <Select virtual={false} options={["approved_update", "no_update_required"].map(value => ({ value, label: t(`closeout.${value}`) }))} />
              </Form.Item>
              <Form.Item name={[name, "document_reference"]} label={t("closeout.documentReference")} rules={[{ required: true, whitespace: true }]}>
                <Input maxLength={500} />
              </Form.Item>
              <Form.Item name={[name, "document_revision"]} label={t("closeout.documentRevision")}><Input maxLength={500} /></Form.Item>
              <Form.Item name={[name, "document_approval_reference"]} label={t("closeout.documentApproval")}><Input maxLength={500} /></Form.Item>
              {fields.length > 2 && <Button onClick={() => remove(name)}>{t("closeout.remove")}</Button>}
            </div>)}
            <Button onClick={() => add()}>{t("closeout.addAction")}</Button>
          </>
        )}</Form.List>
        <Divider />
        <Form.Item name="similar_scope_review" label={t("closeout.scopeReview")} rules={[{ required: true, whitespace: true }]}>
          <Input.TextArea rows={2} maxLength={500} />
        </Form.Item>
      </Form>
    </Modal>
  );
}
