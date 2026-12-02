import { useState } from "react";
import { App, Button, Checkbox, DatePicker, Form, Input, InputNumber, Modal, Select, Space } from "antd";
import { isAxiosError } from "axios";
import type { Dayjs } from "dayjs";
import { useTranslation } from "react-i18next";
import { approveRMAAuthorization, receiveRMAGoods } from "../../api/customerQuality";
import { DataCard } from "../../components/design";
import { usePermission } from "../../hooks/usePermission";
import type { RMAAuthorizationInput, RMADetail, RMAReceiptInput } from "../../types";

type AuthorizationForm = Omit<RMAAuthorizationInput, "valid_from" | "valid_until"> & {
  valid_from?: Dayjs;
  valid_until: Dayjs;
};
type ReceiptForm = Omit<RMAReceiptInput, "received_at"> & { received_at: Dayjs };

export default function RMAReceiptPanel({ record, reload }: { record: RMADetail; reload: () => Promise<void> }) {
  const { t } = useTranslation("customerQuality");
  const { t: tc } = useTranslation("common");
  const { message } = App.useApp();
  const { canApprove, canEdit } = usePermission();
  const [authorizationForm] = Form.useForm<AuthorizationForm>();
  const [receiptForm] = Form.useForm<ReceiptForm>();
  const [dialog, setDialog] = useState<"authorization" | "receipt">();
  const [saving, setSaving] = useState(false);
  const methods = ["physical_return", "samples_only", "documents_only"] as const;
  const open = !["closed", "cancelled"].includes(record.status);

  async function save(operation: Promise<void>) {
    setSaving(true);
    try {
      await operation;
      setDialog(undefined);
      authorizationForm.resetFields();
      receiptForm.resetFields();
      await reload();
      message.success(tc("messages.saveSuccess", "已保存"));
    } catch (error) {
      const detail: unknown = isAxiosError(error) ? error.response?.data?.detail : undefined;
      message.error(typeof detail === "string" ? detail : tc("messages.operationFailed", "操作失败"));
    } finally {
      setSaving(false);
    }
  }

  function authorize(values: AuthorizationForm) {
    if (saving) return;
    void save(approveRMAAuthorization(record.rma_id, {
      ...values,
      serial_numbers: values.serial_numbers ?? [],
      valid_from: values.valid_from?.format("YYYY-MM-DD"),
      valid_until: values.valid_until.format("YYYY-MM-DD"),
    }));
  }

  function receive(values: ReceiptForm) {
    if (saving) return;
    void save(receiveRMAGoods(record.rma_id, { ...values, received_at: values.received_at.format() }));
  }

  return (
    <DataCard title={t("rmaEvidence.title")}>
      <Space wrap size="large">
        <p>{t("rmaEvidence.requested")}：{record.requested_qty}</p>
        <p>{t("rmaEvidence.authorized")}：{record.authorization?.authorized_qty ?? "—"}</p>
        <p>{t("rmaEvidence.received")}：{record.received_qty ?? "—"}</p>
        <p>{t("rmaEvidence.accepted")}：{record.accepted_received_qty ?? "—"}</p>
        {record.product_revision && <p>{t("evidence.partRevision")}：{record.product_revision}</p>}
      </Space>
      {record.authorization && (
        <p>{t(`rmaEvidence.methods.${record.authorization.method}`)} · {record.authorization.receiving_address}
          {" · "}{t("rmaEvidence.validUntil")} {record.authorization.valid_until}
          {" · "}{record.authorization.reason}</p>
      )}
      <Space wrap>
        {open && !record.authorization && canApprove("customer_quality") &&
          <Button onClick={() => setDialog("authorization")}>{t("rmaEvidence.authorize")}</Button>}
        {open && canEdit("erp") &&
          <Button onClick={() => setDialog("receipt")}>{t("rmaEvidence.recordReceipt")}</Button>}
      </Space>
      {record.receipts.length > 0 && (
        <ul>
          {record.receipts.map((receipt) => (
            <li key={receipt.receipt_id}>
              {receipt.receipt_reference} · {receipt.warehouse_location} · {new Date(receipt.received_at).toLocaleString()}
              {" · "}{receipt.serial_numbers.join("、")} · {receipt.accepted_qty}/{receipt.quantity}
              {receipt.exception_reason && <> · {t(`rmaEvidence.exceptions.${receipt.exception_reason}`)}</>}
            </li>
          ))}
        </ul>
      )}
      <Modal title={t("rmaEvidence.authorize")} open={dialog === "authorization"}
        onCancel={() => setDialog(undefined)} onOk={() => authorizationForm.submit()} confirmLoading={saving}>
        <Form form={authorizationForm} layout="vertical" onFinish={authorize}
          initialValues={{ method: "physical_return" }}>
          <Form.Item name="method" label={t("rmaEvidence.method")} rules={[{ required: true }]}>
            <Select options={methods.map((value) => ({ value, label: t(`rmaEvidence.methods.${value}`) }))} />
          </Form.Item>
          <Form.Item name="reason" label={t("rmaEvidence.authorizationReason")} rules={[{ required: true, whitespace: true }]}>
            <Input.TextArea maxLength={2000} />
          </Form.Item>
          <Form.Item name="authorized_qty" label={t("rmaEvidence.authorized")} rules={[{ required: true }]}>
            <InputNumber min={0} max={record.requested_qty} precision={0} />
          </Form.Item>
          <Form.Item name="serial_numbers" label={t("rmaEvidence.serialNumbers")}>
            <Select mode="tags" tokenSeparators={[",", "，"]} />
          </Form.Item>
          <Form.Item name="receiving_address" label={t("rmaEvidence.receivingAddress")}><Input maxLength={200} /></Form.Item>
          <Form.Item name="valid_from" label={t("rmaEvidence.validFrom")}><DatePicker /></Form.Item>
          <Form.Item name="valid_until" label={t("rmaEvidence.validUntil")} rules={[{ required: true }]}><DatePicker /></Form.Item>
        </Form>
      </Modal>
      <Modal title={t("rmaEvidence.recordReceipt")} open={dialog === "receipt"}
        onCancel={() => setDialog(undefined)} onOk={() => receiptForm.submit()} confirmLoading={saving}>
        <Form form={receiptForm} layout="vertical" onFinish={receive}>
          <Form.Item name="receipt_reference" label={t("form.rma.closure.receiptReference")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={200} />
          </Form.Item>
          <Form.Item name="tracking_number" label={t("form.rma.trackingNumber")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={200} />
          </Form.Item>
          <Form.Item name="received_at" label={t("evidence.actualReceiptTime")} rules={[{ required: true }]}><DatePicker showTime /></Form.Item>
          <Form.Item name="quantity" label={t("rmaEvidence.received")} rules={[{ required: true }]}><InputNumber min={1} precision={0} /></Form.Item>
          <Form.Item name="serial_numbers" label={t("rmaEvidence.serialNumbers")} rules={[{ required: true, type: "array", min: 1 }]}>
            <Select mode="tags" tokenSeparators={[",", "，"]} />
          </Form.Item>
          <Form.Item name="batch_no" label={t("form.rma.batchNo")}><Input maxLength={200} /></Form.Item>
          <Form.Item name="receiving_address" label={t("rmaEvidence.receivingAddress")}><Input maxLength={200} /></Form.Item>
          <Form.Item name="warehouse_location" label={t("rmaEvidence.warehouseLocation")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={200} />
          </Form.Item>
          <Form.Item name="package_damaged" valuePropName="checked"><Checkbox>{t("rmaEvidence.damagedPackage")}</Checkbox></Form.Item>
        </Form>
      </Modal>
    </DataCard>
  );
}
