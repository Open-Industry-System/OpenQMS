import { Checkbox, Divider, Form, Input, Modal, Select, Typography } from "antd";
import type { ManagementReview, ManagementReviewReport, ReviewOutput } from "../../types";

const topics = [["suitability", "适宜性"], ["adequacy", "充分性"], ["effectiveness", "有效性"]] as const;
const categories = [
  ["improvement_opportunity", "改进机会"], ["system_change", "体系变更"], ["resource_need", "资源需求"],
] as const;

type EditorValues = {
  conclusions: Record<string, { finding: string; source_ids: string[] }>;
  decisions: Record<string, { reason: string; source_ids: string[]; action_required: boolean; output_id?: string }>;
};

function reportSourceIds(report: ManagementReviewReport) {
  const options = new Map<string, string>();
  for (const section of report.sections) {
    if (!section.data_snapshot || Array.isArray(section.data_snapshot) || typeof section.data_snapshot !== "object") continue;
    const data = section.data_snapshot as Record<string, unknown>;
    const candidates = Array.isArray(data.items) && data.items.length ? data.items : [data];
    for (const item of candidates) {
      const key = item.doc_no || item.source_id || item.source_ref || item.record_id || section.key;
      if (typeof key === "string") options.set(key, `${section.title} · ${key}`);
    }
  }
  return Array.from(options, ([value, label]) => ({ value, label }));
}

export default function ReviewDecisionEditor({ review, report, outputs, onClose, onConfirm }: {
  review: ManagementReview;
  report: ManagementReviewReport;
  outputs: ReviewOutput[];
  onClose: () => void;
  onConfirm: (report: ManagementReviewReport) => void;
}) {
  const [form] = Form.useForm<EditorValues>();
  const sourceOptions = reportSourceIds(report);
  const snapshot = report.snapshot_id || String(review.data_package?.snapshot_id || "");
  return (
    <Modal title="确认体系结论与评审决定" open onCancel={onClose} onOk={() => form.submit()} width={720}>
      <Form form={form} layout="vertical" initialValues={{
        conclusions: Object.fromEntries((report.conclusions || []).map(row => [row.topic, row])),
        decisions: Object.fromEntries((report.decisions || []).map(row => [row.category, {
          ...row, output_id: outputs.find(output => output.category === row.category && output.responsible_id === row.responsible_id)?.output_id,
        }])),
      }} onFinish={values => {
        onConfirm({
          ...report, snapshot_id: snapshot,
          attendees: review.participants?.map(row => row.user_id) || [],
          meeting_minutes: review.meeting_minutes || undefined,
          conclusions: topics.map(([topic]) => ({ topic, snapshot_id: snapshot, ...values.conclusions[topic] })),
          decisions: categories.map(([category]) => {
            const row = values.decisions[category];
            const action = outputs.find(item => item.output_id === row.output_id);
            const confirmed = {
              category, reason: row.reason, source_ids: row.source_ids, snapshot_id: snapshot, action_required: Boolean(row.action_required),
            };
            return action ? {
              ...confirmed, responsible_id: action.responsible_id || undefined, due_date: action.due_date || undefined,
              verification_method: action.verification_method || undefined,
            } : confirmed;
          }),
        });
      }}>
        {topics.map(([topic, label]) => <div key={topic}>
          <Form.Item name={["conclusions", topic, "finding"]} label={`${label}结论`} rules={[{ required: true, whitespace: true }]}>
            <Input.TextArea rows={2} />
          </Form.Item>
          <Form.Item name={["conclusions", topic, "source_ids"]} label={`${label}依据`} rules={[{ required: true }]}>
            <Select mode="multiple" options={sourceOptions} />
          </Form.Item>
        </div>)}
        <Divider />
        {categories.map(([category, label]) => <div key={category}>
          <Form.Item name={["decisions", category, "reason"]} label={`${label}决定及理由`} rules={[{ required: true, whitespace: true }]}>
            <Input.TextArea rows={2} />
          </Form.Item>
          <Form.Item name={["decisions", category, "source_ids"]} label={`${label}依据`} rules={[{ required: true }]}>
            <Select mode="multiple" options={sourceOptions} />
          </Form.Item>
          <Form.Item name={["decisions", category, "action_required"]} valuePropName="checked">
            <Checkbox>需要执行措施</Checkbox>
          </Form.Item>
          <Form.Item noStyle shouldUpdate>
            {({ getFieldValue }) => getFieldValue(["decisions", category, "action_required"]) && (
              <Form.Item name={["decisions", category, "output_id"]} label="对应实际行动" rules={[{ required: true }]}>
                <Select options={outputs.filter(row => row.category === category && row.responsible_id && row.due_date && row.verification_method)
                  .map(row => ({ value: row.output_id, label: row.description }))}
                  notFoundContent="请先在评审输出措施中登记责任人、期限和验证方法" />
              </Form.Item>
            )}
          </Form.Item>
        </div>)}
        {sourceOptions.length === 0 && <Typography.Text>请先生成带有来源依据的评审草稿。</Typography.Text>}
      </Form>
    </Modal>
  );
}
