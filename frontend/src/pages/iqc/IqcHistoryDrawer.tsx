import { useEffect, useState } from "react";
import { Alert, App, Button, Descriptions, Drawer, Form, Input, InputNumber, Space, Table, Tag } from "antd";
import { useTranslation } from "react-i18next";
import { amendInspection, getInspectionHistory } from "../../api/iqc";
import type { IqcHistoryEvent, IqcInspectionDetail, IqcInspectionHistory } from "../../types";

export default function IqcHistoryDrawer({ inspection, reload, onClose }: {
  inspection: IqcInspectionDetail;
  reload: () => Promise<void>;
  onClose: () => void;
}) {
  const { t, i18n } = useTranslation("iqc");
  const { message } = App.useApp();
  const inspectionId = inspection.inspection_id;
  const [history, setHistory] = useState<IqcInspectionHistory | null>(null);
  const [error, setError] = useState(false);
  const [requestKey, setRequestKey] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let active = true;
    getInspectionHistory(inspectionId)
      .then((result) => { if (active) setHistory(result); })
      .catch(() => { if (active) setError(true); });
    return () => { active = false; };
  }, [inspectionId]);

  const formatTime = (value: string | null | undefined) => value ? new Date(value).toLocaleString(i18n.language) : "—";
  const decision = history?.original_decision;
  const submit = async (values: { after: number; reason: string; evidence_ref: string }) => {
    if (!history || !inspection.lot_no || !requestKey || saving) return;
    setSaving(true);
    try {
      await amendInspection(inspectionId, {
        reason: values.reason, evidence_ref: values.evidence_ref, affected_lot: inspection.lot_no,
        expected_revision: history.amendment_revision,
        change: { sample_defect_qty: { before: history.sample_defect_qty, after: values.after } },
      }, requestKey);
    } catch (failure) {
      const detail: unknown = (failure as { response?: { data?: { detail?: unknown } } }).response?.data?.detail;
      message.error(typeof detail === "string" ? detail : t("history.saveFailed"));
      setSaving(false);
      return;
    }
    setRequestKey(null);
    message.success(t("history.saved"));
    try {
      setHistory(await getInspectionHistory(inspectionId));
      await reload();
    } catch {
      setError(true);
    } finally {
      setSaving(false);
    }
  };
  return <Drawer open title={t("history.title")} onClose={onClose} width={760} getContainer={false}
    loading={!history && !error}>
    {error && <Alert type="error" message={t("history.loadFailed")} />}
    {history && <>
      <Descriptions bordered column={1} size="small">
        <Descriptions.Item label={t("history.originalDecision")}>
          {decision?.result ? t(`status.result.${decision.result}`) : "—"}
        </Descriptions.Item>
        <Descriptions.Item label={t("history.reviewer")}>
          {decision?.actor_name ?? decision?.actor_id ?? "—"}
        </Descriptions.Item>
        <Descriptions.Item label={t("history.time")}>{formatTime(decision?.occurred_at)}</Descriptions.Item>
        {history.amendment_revision > 0 && <Descriptions.Item label={t("history.currentCount")}>
          {history.sample_defect_qty}
        </Descriptions.Item>}
      </Descriptions>
      {history.can_amend && !requestKey && <Button style={{ marginTop: 12 }}
        onClick={() => setRequestKey(crypto.randomUUID())}>{t("history.amend")}</Button>}
      {history.can_amend && requestKey && <Form layout="vertical" onFinish={submit} style={{ marginTop: 12 }}>
        <Form.Item label={t("history.currentCount")}><Input readOnly value={history.sample_defect_qty} /></Form.Item>
        <Form.Item name="after" label={t("history.correctedCount")} rules={[{ required: true }]}>
          <InputNumber min={0} max={history.sample_qty ?? undefined} precision={0} />
        </Form.Item>
        <Form.Item name="reason" label={t("history.amendmentReason")} rules={[{ required: true, whitespace: true }]}>
          <Input.TextArea maxLength={2000} />
        </Form.Item>
        <Form.Item name="evidence_ref" label={t("history.amendmentEvidence")} rules={[{ required: true, whitespace: true }]}>
          <Input maxLength={150} />
        </Form.Item>
        <Space>
          <Button type="primary" htmlType="submit" loading={saving}>{t("history.saveAmendment")}</Button>
          <Button disabled={saving} onClick={() => setRequestKey(null)}>{t("history.cancelAmendment")}</Button>
        </Space>
      </Form>}
      <Table<IqcHistoryEvent> size="small" pagination={{ pageSize: 10, hideOnSinglePage: true }}
        style={{ marginTop: 16 }} dataSource={history.events}
        rowKey={(event) => `${event.inspection_id}/${event.type}/${event.evidence}/${event.occurred_at}`}
        columns={[
          { title: t("history.event"), dataIndex: "type", render: (type, event) => {
            if (event.change) {
              const { before, after } = event.change.sample_defect_qty;
              return <Space direction="vertical" size={2}>
                {t("history.countChange", { before, after })}
                {event.reason}
                {event.impact_review && <Tag color="orange">{t("history.impactReview")}</Tag>}
              </Space>;
            }
            if (event.result) return `${t(`history.types.${type}`)} · ${t(`status.result.${event.result}`)}`;
            if (event.receipt_status) return `${t(`history.types.${type}`)} · ${t(`inventory.states.${event.receipt_status}`)}`;
            return t(`history.types.${type}`);
          } },
          { title: t("table.inspectionNo"), dataIndex: "inspection_no" },
          { title: t("history.time"), dataIndex: "occurred_at", render: formatTime },
          { title: t("history.actor"), render: (_, event) => event.actor_name ?? event.actor_id ?? "—" },
          { title: t("history.evidence"), dataIndex: "evidence", render: (evidence, event) => {
            if (!event.impact_review) return evidence;
            const review = event.impact_review;
            const sources = [...review.release_references, ...review.pending_release_ids, ...review.disposition_references, ...review.shipment_numbers,
              ...review.work_order_numbers, ...review.scar_ids];
            return <Space direction="vertical" size={2}>{evidence}{sources.join("、")}</Space>;
          } },
        ]} />
    </>}
  </Drawer>;
}
