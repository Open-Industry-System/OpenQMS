import { DatePicker, Form, Input, Modal, Select } from "antd";
import type { Dayjs } from "dayjs";
import { useTranslation } from "react-i18next";
import type { APQPProject, APQPReviewCondition } from "../../../types";

type FormValues = Omit<APQPReviewCondition, "due_at" | "allowed_work"> & {
  due_at: Dayjs;
  allowed_work: string;
};

export default function APQPConditionalReview({ project, open, busy, onClose, onSave }: {
  project: APQPProject;
  open: boolean;
  busy: boolean;
  onClose: () => void;
  onSave: (condition: APQPReviewCondition) => Promise<boolean>;
}) {
  const { t } = useTranslation("apqp");
  const [form] = Form.useForm<FormValues>();
  const owners = new Map(
    (project.team_members || []).flatMap((member) => member.user_id ? [[member.user_id, member.name] as const] : []),
  );
  if (project.project_owner_id && !owners.has(project.project_owner_id)) {
    owners.set(project.project_owner_id, t("workflow.projectOwner"));
  }
  if (!owners.has(project.created_by)) owners.set(project.created_by, project.created_by_name);

  const save = async (values: FormValues) => {
    if (await onSave({ ...values, due_at: values.due_at.toISOString(), allowed_work: [values.allowed_work] })) {
      form.resetFields();
      onClose();
    }
  };

  return (
    <Modal open={open} title={t("workflow.conditional")} onCancel={onClose} onOk={form.submit} confirmLoading={busy}>
      <Form form={form} layout="vertical" onFinish={save}>
        <Form.Item name="name" label={t("workflow.condition")} rules={[{ required: true, whitespace: true }]}>
          <Input maxLength={200} />
        </Form.Item>
        <Form.Item name="owner_id" label={t("workflow.owner")} rules={[{ required: true }]}>
          <Select options={Array.from(owners, ([value, label]) => ({ value, label }))} />
        </Form.Item>
        <Form.Item name="due_at" label={t("workflow.dueAt")} rules={[{ required: true }]}>
          <DatePicker showTime />
        </Form.Item>
        <Form.Item name="allowed_work" label={t("workflow.allowedWork")} rules={[{ required: true, whitespace: true }]}>
          <Input maxLength={200} />
        </Form.Item>
        <Form.Item name="verification_evidence" label={t("workflow.verification")} rules={[{ required: true, whitespace: true }]}>
          <Input.TextArea maxLength={2000} />
        </Form.Item>
      </Form>
    </Modal>
  );
}
