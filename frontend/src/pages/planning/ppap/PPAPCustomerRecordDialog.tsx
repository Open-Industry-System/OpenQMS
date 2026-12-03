import { DatePicker, Form, Input, InputNumber, Modal, Select } from "antd";
import type { Dayjs } from "dayjs";
import { useTranslation } from "react-i18next";
import type { PPAPCustomerRecord, PPAPSubmission } from "../../../types";

type FormValues = Pick<PPAPCustomerRecord, "receipt_no" | "receipt_reference" | "status" | "production_scope" | "batch_no" | "quantity_limit">
  & { decided_at: Dayjs; expires_at?: Dayjs };

export default function PPAPCustomerRecordDialog({ document, mode, busy, onClose, onSave }: {
  document: PPAPSubmission;
  mode: "submission" | "decision" | null;
  busy: boolean;
  onClose: () => void;
  onSave: (record: PPAPCustomerRecord) => Promise<boolean>;
}) {
  const [form] = Form.useForm<FormValues>();
  const status = Form.useWatch("status", form);
  const { t } = useTranslation("ppap");

  const save = async (values: FormValues) => {
    if (await onSave({
      ...values, revision: document.revision, customer_name: document.customer_name, part_no: document.part_no,
      drawing_revision: document.drawing_revision, manufacturing_site: document.manufacturing_site,
      decided_at: values.decided_at.toISOString(), expires_at: values.expires_at?.toISOString(),
    })) {
      form.resetFields();
      onClose();
    }
  };

  return (
    <Modal open={mode !== null} onCancel={onClose} onOk={form.submit} confirmLoading={busy} destroyOnHidden
      title={t(mode === "submission" ? "customer.registerSubmission" : "customer.registerDecision")}>
      <Form form={form} layout="vertical" preserve={false} onFinish={save}>
        <Form.Item name="receipt_no" label={t("customer.receipt")} rules={[{ required: true, whitespace: true }]}>
          <Input maxLength={200} />
        </Form.Item>
        <Form.Item name="receipt_reference" label={t("customer.reference")} rules={[{ required: true, whitespace: true }]}>
          <Input maxLength={500} />
        </Form.Item>
        <Form.Item name="decided_at" label={t("customer.occurredAt")} rules={[{ required: true }]}>
          <DatePicker showTime />
        </Form.Item>
        {mode === "decision" && (
          <>
            <Form.Item name="status" label={t("customer.decision")} rules={[{ required: true }]}>
              <Select options={["approved", "interim_approved", "rejected"].map((value) => ({
                value, label: t(`customer.status.${value}`),
              }))} />
            </Form.Item>
            <Form.Item name="production_scope" label={t("customer.productionScope")} rules={[{ required: true, whitespace: true }]}>
              <Input.TextArea maxLength={500} />
            </Form.Item>
            {status === "interim_approved" && (
              <>
                <Form.Item name="batch_no" label={t("package.trialBatch")} rules={[{ required: true, whitespace: true }]}>
                  <Input maxLength={100} />
                </Form.Item>
                <Form.Item name="quantity_limit" label={t("customer.quantity")} rules={[{ required: true }]}>
                  <InputNumber min={1} precision={0} />
                </Form.Item>
                <Form.Item name="expires_at" label={t("customer.expires")} rules={[{ required: true }]}>
                  <DatePicker showTime />
                </Form.Item>
              </>
            )}
          </>
        )}
      </Form>
    </Modal>
  );
}
