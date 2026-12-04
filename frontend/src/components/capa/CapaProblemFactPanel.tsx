import { App, Button, Card, Descriptions, Form, Input, InputNumber, Space } from "antd";
import type { CAPAReport, CapaProblemFact } from "../../types";
import { useTranslation } from "react-i18next";

type ProblemFactForm = Omit<CapaProblemFact, "unit" | "recorded_mm" | "attachments"> & {
  readings: string;
  reference: string;
  reason?: string;
};

export default function CapaProblemFactPanel({ report, canEdit, saving, onSave }: {
  report: CAPAReport;
  canEdit: boolean;
  saving: boolean;
  onSave: (updates: { d2_fact: CapaProblemFact; revision_reason?: string }) => Promise<void>;
}) {
  const { t } = useTranslation("capa");
  const { message } = App.useApp();
  const previous = report.d2_fact;
  const fact = {
    ...previous,
    part_no: report.part_no || previous?.part_no,
    part_revision: report.part_revision || previous?.part_revision,
    lot_no: report.lot_no || previous?.lot_no,
    readings: previous?.recorded_mm?.join("、") || "",
    reference: previous?.attachments[0]?.reference,
  };
  const submit = async ({ readings, reference, reason, ...values }: ProblemFactForm) => {
    const numbers = readings.split(/[\s,，、]+/).filter(Boolean).map(Number);
    if (!numbers.length || !numbers.every(Number.isFinite)) {
      message.error(t("fact.invalidReadings", "请输入可核对的原始毫米量测值"));
      return;
    }
    await onSave({
      d2_fact: { ...values, unit: "mm", recorded_mm: numbers, attachments: [{ reference, lot_no: values.lot_no }] },
      revision_reason: reason,
    }).catch(() => undefined);
  };
  if (!canEdit && !previous) return null;
  return (
    <Card size="small" title={t("fact.title", "D2 原始量测与批次凭证")} style={{ marginTop: 16 }}>
      {!canEdit ? (
        <Descriptions column={2} items={[
          { key: "lot", label: t("fact.lot", "异常批次"), children: previous?.lot_no },
          { key: "step", label: t("fact.step", "发生工序"), children: previous?.process_step },
          { key: "sample", label: t("fact.sample", "抽样数"), children: previous?.sample_size },
          { key: "measured", label: t("fact.readings", "原始毫米值"), children: fact.readings },
        ]} />
      ) : (
        <Form<ProblemFactForm> layout="vertical" initialValues={fact} onFinish={(values) => void submit(values)}>
          <Space wrap>
            <Form.Item name="part_no" label={t("fact.part", "料号")} rules={[{ required: true }]}>
              <Input readOnly={!!report.part_no} />
            </Form.Item>
            <Form.Item name="part_revision" label={t("fact.revision", "图纸版本")} rules={[{ required: true }]}>
              <Input readOnly={!!report.part_revision} />
            </Form.Item>
            <Form.Item name="lot_no" label={t("fact.lot", "异常批次")} rules={[{ required: true }]}>
              <Input readOnly={!!report.lot_no} />
            </Form.Item>
          </Space>
          <Space wrap>
            <Form.Item name="process_step" label={t("fact.step", "发生工序")} rules={[{ required: true }]}><Input /></Form.Item>
            <Form.Item name="characteristic" label={t("fact.characteristic", "量测特性")} rules={[{ required: true }]}><Input /></Form.Item>
          </Space>
          <Space wrap>
            <Form.Item name="lot_quantity" label={t("fact.quantity", "批次总数")} rules={[{ required: true }]}>
              <InputNumber min={1} precision={0} />
            </Form.Item>
            <Form.Item name="sample_size" label={t("fact.sample", "抽样数")} rules={[{ required: true }]}>
              <InputNumber min={1} precision={0} />
            </Form.Item>
            <Form.Item name="sample_nonconforming" label={t("fact.defects", "样本超差数")} rules={[{ required: true }]}>
              <InputNumber min={0} precision={0} />
            </Form.Item>
            <Form.Item name="lot_nonconforming" label={t("fact.sortedDefects", "全数分选超差数")}>
              <InputNumber min={0} precision={0} />
            </Form.Item>
          </Space>
          <Form.Item name="readings" label={t("fact.readings", "原始毫米值")} rules={[{ required: true }]}>
            <Input placeholder={t("fact.readingsHint", "多个读数用逗号分隔")} />
          </Form.Item>
          <Form.Item name="reference" label={t("fact.reference", "原始量测凭证编号或链接")} rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          {previous && <Form.Item name="reason" label={t("fact.revisionReason", "更正依据")} rules={[{ required: true, whitespace: true }]}>
            <Input.TextArea rows={2} />
          </Form.Item>}
          <Button type="primary" htmlType="submit" loading={saving}>{t("fact.save", "保存批次与量测凭证")}</Button>
        </Form>
      )}
    </Card>
  );
}
