import { useEffect, useState } from "react";
import { Alert, App, Form, Input, Modal, Select, Spin } from "antd";
import { useTranslation } from "react-i18next";
import { listManualLateralCandidates, saveManualLateralAssessment, type LateralAssessmentCandidate } from "../../api/capa";

export default function ManualLateralAssessmentModal({ capaId, userId, onClose }: {
  capaId: string;
  userId: string;
  onClose: () => void;
}) {
  const { t } = useTranslation("capa");
  const { message } = App.useApp();
  const [candidates, setCandidates] = useState<LateralAssessmentCandidate[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [form] = Form.useForm<{
    reason: string;
    decision: "notify" | "skip";
    followUp: string;
    evidence?: string;
  }>();

  useEffect(() => {
    let alive = true;
    void listManualLateralCandidates(capaId).then(
      (items) => { if (alive) setCandidates(items); },
      () => { if (alive) setLoadFailed(true); },
    ).finally(() => { if (alive) setLoading(false); });
    return () => { alive = false; };
  }, [capaId]);

  const submit = async () => {
    const values = await form.validateFields().catch(() => null);
    if (!values) return;
    setSaving(true);
    try {
      await saveManualLateralAssessment(capaId, candidates.map((candidate) => ({
        ...candidate, status: "evaluated", decision: values.decision, reason: values.reason.trim(),
        responsible_user_id: userId, follow_up_action: values.followUp.trim(),
        evidence_refs: [values.evidence?.trim() || `${candidate.product_line_code} · ${candidate.hit_criteria.join(" / ")}`],
      })));
      message.success(t("lateral.manualSaved", "已保存人工评估"));
      onClose();
    } catch {
      message.error(t("lateral.manualFailed", "保存失败，请核对目标厂线及其授权"));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Modal
      open title={t("lateral.manualTitle", "人工相似风险评估")} onCancel={onClose}
      onOk={() => void submit()} okText={t("lateral.manualSubmit", "保存评估")}
      confirmLoading={saving} okButtonProps={{ disabled: loading || candidates.length === 0 }}
    >
      {loading && <Spin />}
      {loadFailed && <Alert type="error" message={t("lateral.manualUnavailable", "相似范围读取失败")} />}
      {!loading && !loadFailed && candidates.length === 0 && <Alert type="info" message={t("lateral.manualEmpty", "当前授权范围内没有相似产品线")} />}
      {candidates.length > 0 && <>
        <p>{t("lateral.manualCriteria", "命中依据")}</p>
        <ul>{candidates.map((item) => <li key={item.product_line_code}>{item.product_line_code} · {item.hit_criteria.join(" / ")}</li>)}</ul>
        <Form form={form} layout="vertical" initialValues={{
          decision: "notify", followUp: t("lateral.manualFollowUpDefault", "核对适用批次和预防控制并保存现场记录"),
        }}>
          <Form.Item name="reason" label={t("lateral.manualReason", "评估理由")} rules={[{ required: true, whitespace: true }]}>
            <Input.TextArea rows={3} maxLength={2000} />
          </Form.Item>
          <Form.Item name="decision" label={t("lateral.manualDecision", "处理决定")}>
            <Select options={[{ value: "notify", label: t("lateral.manualNotify", "要求跟进") },
              { value: "skip", label: t("lateral.manualSkip", "无需跟进") }]} />
          </Form.Item>
          <Form.Item name="followUp" label={t("lateral.manualFollowUp", "跟进事项")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={2000} />
          </Form.Item>
          <Form.Item name="evidence" label={t("lateral.manualEvidence", "补充凭据编号或链接")}>
            <Input maxLength={2000} />
          </Form.Item>
        </Form>
      </>}
    </Modal>
  );
}
