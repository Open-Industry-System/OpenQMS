import { useEffect, useState } from "react";
import { Alert, App, Button, Form, Input, InputNumber, Modal, Space, Spin, Typography } from "antd";
import { isAxiosError } from "axios";
import dayjs from "dayjs";
import { useTranslation } from "react-i18next";
import { closeSPCAlarm, correctSPCSample, getSPCReaction, getSPCSample, recordSPCReaction } from "../../api/spc";
import type { SampleBatch, SPCReactionContext, SPCReactionInput } from "../../types/spc";

function errorDetail(error: unknown, fallback: string) {
  const detail: unknown = isAxiosError(error) ? error.response?.data?.detail : undefined;
  return typeof detail === "string" ? detail : fallback;
}

type Measurements = { values?: number[]; inspected_count?: number; defect_count?: number; reason: string };

export function SampleCorrectionDialog({ chartId, batchId, canEdit, onClose, onSaved }: {
  chartId: string; batchId: string; canEdit: boolean; onClose: () => void; onSaved: (replacementId: string) => void;
}) {
  const { t } = useTranslation("spc");
  const { message } = App.useApp();
  const [batch, setBatch] = useState<SampleBatch>();
  const [original, setOriginal] = useState<SampleBatch>();
  const [error, setError] = useState<string>();
  const [saving, setSaving] = useState(false);
  const [form] = Form.useForm<Measurements>();

  useEffect(() => {
    let active = true;
    getSPCSample(chartId, batchId).then(async (next) => {
      if (active) setBatch(next);
      if (next.replaces_batch_id) {
        const earlier = await getSPCSample(chartId, next.replaces_batch_id);
        if (active) setOriginal(earlier);
      }
    }).catch((failure) => { if (active) setError(errorDetail(failure, t("workflow.loadFailed"))); });
    return () => { active = false; };
  }, [chartId, batchId, t]);

  async function submit(values: Measurements) {
    setSaving(true);
    try {
      const saved = await correctSPCSample(chartId, batchId, values);
      message.success(t("workflow.saved"));
      onSaved(saved.batch_id);
    } catch (failure) {
      setError(errorDetail(failure, t("workflow.saveFailed")));
    } finally {
      setSaving(false);
    }
  }

  const readings = (sample: SampleBatch) => sample.values.length ? sample.values.join(" / ") : (
    `${t("detail.dataEntry.inspectedCount")} ${sample.inspected_count ?? "–"} · ${t("detail.dataEntry.defectCount")} ${sample.defect_count ?? "–"}`
  );
  return (
    <Modal open title={t(canEdit ? "workflow.correctSample" : "workflow.viewSample")} onCancel={onClose}
      footer={canEdit ? undefined : null} okText={t("workflow.save")} onOk={() => form.submit()} confirmLoading={saving}
      okButtonProps={{ disabled: !batch }}>
      {error && <Alert type="error" message={error} showIcon />}
      {!batch && !error && <Spin />}
      {batch && (
        <>
          <Typography.Paragraph>{batch.batch_no} · {readings(batch)}</Typography.Paragraph>
          {original && <Typography.Paragraph>{t("workflow.previousReading")} {readings(original)}</Typography.Paragraph>}
          {canEdit && (
            <Form form={form} layout="vertical" initialValues={batch} onFinish={submit}>
              {batch.values.length > 0 ? batch.values.map((_, index) => (
                <Form.Item key={index} name={["values", index]} label={t("workflow.reading", { index: index + 1 })} rules={[{ required: true }]}>
                  <InputNumber />
                </Form.Item>
              )) : (
                <Space align="start">
                  <Form.Item name="inspected_count" label={t("detail.dataEntry.inspectedCount")} rules={[{ required: true }]}>
                    <InputNumber min={1} precision={0} />
                  </Form.Item>
                  <Form.Item name="defect_count" label={t("detail.dataEntry.defectCount")} rules={[{ required: true }]}>
                    <InputNumber min={0} precision={0} />
                  </Form.Item>
                </Space>
              )}
              <Form.Item name="reason" label={t("workflow.correctionReason")} rules={[{ required: true, whitespace: true, message: t("workflow.reasonRequired") }]}>
                <Input.TextArea rows={2} maxLength={1000} />
              </Form.Item>
            </Form>
          )}
        </>
      )}
    </Modal>
  );
}

type ReactionForm = Omit<SPCReactionInput, "affected_batches"> & { affected_batches: string };
const reactionTextFields = ["containment", "affected_batches", "cause", "owner", "recheck_reference", "recovery_evidence"] as const;

export function AlarmReactionDialog({ alarmId, canEdit, canApprove, onClose, onSaved }: {
  alarmId: string; canEdit: boolean; canApprove: boolean; onClose: () => void; onSaved: () => void;
}) {
  const { t } = useTranslation("spc");
  const { message } = App.useApp();
  const [context, setContext] = useState<SPCReactionContext>();
  const [error, setError] = useState<string>();
  const [saving, setSaving] = useState(false);
  const [form] = Form.useForm<ReactionForm>();
  const [reviewForm] = Form.useForm<{ reason: string }>();

  useEffect(() => {
    let active = true;
    getSPCReaction(alarmId).then((next) => { if (active) setContext(next); })
      .catch((failure) => { if (active) setError(errorDetail(failure, t("workflow.loadFailed"))); });
    return () => { active = false; };
  }, [alarmId, t]);

  async function persist(action: () => Promise<unknown>) {
    setSaving(true);
    setError(undefined);
    try {
      await action();
      message.success(t("workflow.saved"));
      onSaved();
    } catch (failure) {
      setError(errorDetail(failure, t("workflow.saveFailed")));
    } finally {
      setSaving(false);
    }
  }

  const reaction = context?.alarm.reaction;
  const editable = canEdit && ["acknowledged", "pending_review"].includes(context?.alarm.status ?? "");
  const reviewable = canApprove && context?.alarm.status === "pending_review" && reaction;
  const defaults = reaction ? { ...reaction, affected_batches: reaction.affected_batches.join("\n"), due_at: dayjs(reaction.due_at).format("YYYY-MM-DDTHH:mm") }
    : { affected_batches: context?.batch_no ?? "" };

  return (
    <Modal open title={t("workflow.reaction")} onCancel={onClose} width={620} footer={null}>
      {error && <Alert type="error" message={error} showIcon />}
      {!context && !error && <Spin />}
      {context && (
        <>
          <Typography.Title level={5}>{t("workflow.reactionPlan")}</Typography.Title>
          {context.plans.length ? context.plans.map((plan) => (
            <Typography.Paragraph key={`${plan.version_id}-${plan.reaction_plan}`}>
              {plan.document_no} V{plan.version} · {plan.reaction_plan}
            </Typography.Paragraph>
          )) : <Typography.Paragraph>{t("workflow.noReactionPlan")}</Typography.Paragraph>}
          {context.alarm.status === "open" && <Alert type="info" message={t("workflow.acknowledgeFirst")} showIcon />}
          {(editable || reaction) && (
            <Form form={form} layout="vertical" disabled={!editable || saving} initialValues={defaults} onFinish={(values) => persist(() => recordSPCReaction(alarmId, {
              ...values,
              affected_batches: values.affected_batches.split(/[\n,，]/).map((value) => value.trim()).filter(Boolean),
              due_at: dayjs(values.due_at).toISOString(), expected_version: reaction?.version,
            }))}>
              {reactionTextFields.map((field) => (
                <Form.Item key={field} name={field} label={t(`workflow.${field}`)} rules={[{ required: true, whitespace: true }]}>
                  <Input.TextArea rows={2} maxLength={1000} />
                </Form.Item>
              ))}
              <Form.Item name="due_at" label={t("workflow.due_at")} rules={[{ required: true }]}>
                <Input type="datetime-local" />
              </Form.Item>
              {editable && <Button htmlType="submit" type="primary" loading={saving}>{t("workflow.submitForReview")}</Button>}
            </Form>
          )}
          {reviewable && (
            <Form form={reviewForm} layout="vertical" onFinish={({ reason }) => persist(() => closeSPCAlarm(alarmId, reaction.version, reason))}>
              <Form.Item name="reason" label={t("workflow.reviewReason")} rules={[{ required: true, whitespace: true }]}>
                <Input.TextArea rows={2} maxLength={1000} />
              </Form.Item>
              <Button htmlType="submit" loading={saving}>{t("workflow.closeAlarm")}</Button>
            </Form>
          )}
          {reaction?.review_reason && <Typography.Paragraph>{t("workflow.reviewReason")} {reaction.review_reason}</Typography.Paragraph>}
        </>
      )}
    </Modal>
  );
}
