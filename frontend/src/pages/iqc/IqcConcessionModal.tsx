import { useState } from "react";
import { App, Checkbox, Form, Input, InputNumber, Modal } from "antd";
import { useTranslation } from "react-i18next";
import { approveConcession } from "../../api/iqc";
import type { IqcConcessionRequest, IqcInspectionDetail } from "../../types";

type ConcessionForm = Omit<IqcConcessionRequest, "lot_no" | "part_revision" | "customer_approval_status">;

export default function IqcConcessionModal({ inspection, onClose, reload }: {
  inspection: IqcInspectionDetail;
  onClose: () => void;
  reload: () => Promise<void>;
}) {
  const { t } = useTranslation("iqc");
  const { message } = App.useApp();
  const [form] = Form.useForm<ConcessionForm>();
  const [saving, setSaving] = useState(false);
  const customerApproval = Form.useWatch("customer_approval_required", form);
  const requiredText = [{ required: true, whitespace: true }];

  const submit = async (values: ConcessionForm) => {
    if (!inspection.lot_no || !inspection.part_revision || saving) return;
    setSaving(true);
    try {
      await approveConcession(inspection.inspection_id, {
        ...values,
        lot_no: inspection.lot_no,
        part_revision: inspection.part_revision,
        customer_approval_status: values.customer_approval_required ? "approved" : "not_required",
      });
      message.success(t("messages.concessionApproved"));
      onClose();
      await reload();
    } catch (error) {
      const detail: unknown = (error as { response?: { data?: { detail?: unknown } } }).response?.data?.detail;
      message.error(typeof detail === "string" ? detail : t("inventory.saveFailed"));
    } finally {
      setSaving(false);
    }
  };

  return <Modal open title={t("actions.approveConcession")} onOk={() => form.submit()}
    onCancel={onClose} confirmLoading={saving}>
    <Form form={form} layout="vertical" onFinish={submit} initialValues={{ customer_approval_required: true }}>
      <Form.Item label={t("table.lotNo")}><Input readOnly value={inspection.lot_no ?? ""} /></Form.Item>
      <Form.Item label={t("concession.partRevision")}><Input readOnly value={inspection.part_revision ?? ""} /></Form.Item>
      <Form.Item name="reason" label={t("inventory.reason")} rules={requiredText}>
        <Input.TextArea maxLength={2000} />
      </Form.Item>
      <Form.Item name="risk_assessment" label={t("concession.riskAssessment")} rules={requiredText}>
        <Input.TextArea maxLength={2000} />
      </Form.Item>
      <Form.Item name="purpose" label={t("concession.purpose")} rules={requiredText}>
        <Input maxLength={2000} />
      </Form.Item>
      <Form.Item name="approved_quantity" label={t("concession.approvedQuantity")} rules={[{ required: true }]}>
        <InputNumber min={1} precision={0} max={inspection.lot_qty ?? undefined} />
      </Form.Item>
      <Form.Item name="valid_until" label={t("concession.validUntil")} rules={[{ required: true }]}>
        <Input type="date" />
      </Form.Item>
      <Form.Item name="marking_reference" label={t("concession.markingReference")} rules={requiredText}>
        <Input maxLength={150} />
      </Form.Item>
      <Form.Item name="customer_approval_required" valuePropName="checked">
        <Checkbox>{t("concession.customerApprovalRequired")}</Checkbox>
      </Form.Item>
      {customerApproval && <>
        <Form.Item name="customer_reference" label={t("concession.customerReference")} rules={requiredText} preserve={false}>
          <Input maxLength={150} />
        </Form.Item>
        <Form.Item name="customer_approval_reference" label={t("concession.customerApprovalReference")}
          rules={requiredText} preserve={false}>
          <Input maxLength={150} />
        </Form.Item>
      </>}
    </Form>
  </Modal>;
}
