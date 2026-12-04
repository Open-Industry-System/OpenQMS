import { useState } from "react";
import { App, Button, Form, Input, Modal, Select, Space } from "antd";
import { isAxiosError } from "axios";
import { useTranslation } from "react-i18next";
import { updateComplaint } from "../../api/customerQuality";
import { DataCard } from "../../components/design";
import type { CustomerComplaintDetail } from "../../types";

type ImpactForm = { evidence: string; origin?: "incoming" | "field"; units?: { serial: string; shipment?: string }[] };

export default function ComplaintImpactPanel({ complaint, canApprove, reload }: {
  complaint: CustomerComplaintDetail;
  canApprove: boolean;
  reload: () => Promise<void>;
}) {
  const { t } = useTranslation("customerQuality");
  const { t: tc } = useTranslation("common");
  const { message } = App.useApp();
  const [form] = Form.useForm<ImpactForm>();
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const shipments = complaint.affected_scope.customer_shipments;

  function show() {
    form.setFieldsValue({
      evidence: undefined,
      origin: complaint.confirmation_origin ?? undefined,
      units: complaint.confirmed_serial_numbers.length > 0
        ? complaint.confirmed_serial_numbers.map((serial) => ({ serial, shipment: complaint.confirmed_shipment_ids[serial] }))
        : [],
    });
    setOpen(true);
  }

  async function save({ evidence, origin, units = [] }: ImpactForm) {
    if (saving) return;
    const confirmed = new Map<string, { serial: string; shipment?: string }>();
    for (const unit of units) {
      const serial = unit.serial.trim();
      const key = serial.normalize("NFKC").toLowerCase();
      if (confirmed.has(key)) {
        message.error(t("impact.duplicateSerial"));
        return;
      }
      confirmed.set(key, { serial, shipment: unit.shipment });
    }
    setSaving(true);
    try {
      await updateComplaint(complaint.complaint_id, {
        impact_qty: confirmed.size,
        confirmed_serial_numbers: [...confirmed.values()].map((unit) => unit.serial),
        confirmation_evidence_ref: evidence,
        confirmation_origin: origin,
        confirmed_shipment_ids: Object.fromEntries([...confirmed.values()].flatMap(({ serial, shipment }) =>
          shipment ? [[serial, shipment]] : [],
        )),
      });
      setOpen(false);
      await reload();
      message.success(tc("messages.saveSuccess"));
    } catch (error) {
      const detail: unknown = isAxiosError(error) ? error.response?.data?.detail : undefined;
      message.error(typeof detail === "string" ? detail : tc("messages.operationFailed"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <DataCard title={t("impact.title")}>
      <Space wrap size="large">
        <p>{t("impact.reported")}：{complaint.reported_quantity ?? "—"}</p>
        <p>{t("impact.confirmed")}：{complaint.confirmed_quantity ?? "—"}</p>
        {complaint.confirmation_evidence_ref && <p>{t("impact.evidence")}：{complaint.confirmation_evidence_ref}</p>}
        {canApprove && !["closed", "cancelled"].includes(complaint.status) &&
          <Button onClick={show}>{t("impact.confirm")}</Button>}
      </Space>
      {complaint.confirmed_serial_numbers.length > 0 && (
        <ul>{complaint.confirmed_serial_numbers.map((serial) => (
          <li key={serial}>{serial}{complaint.confirmed_shipment_ids[serial] && ` · ${complaint.confirmed_shipment_ids[serial]}`}</li>
        ))}</ul>
      )}
      <Modal title={t("impact.confirm")} open={open} forceRender
        onCancel={() => setOpen(false)} onOk={() => form.submit()} confirmLoading={saving}>
        <Form form={form} layout="vertical" onFinish={save}>
          <Form.Item name="evidence" label={t("impact.evidence")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={200} />
          </Form.Item>
          <Form.Item name="origin" label={t("impact.origin")}>
            <Select allowClear options={["incoming", "field"].map((value) => ({ value, label: t(`impact.${value}`) }))} />
          </Form.Item>
          <Form.List name="units">
            {(fields, { add, remove }) => (
              <>
                {fields.map(({ key, name }) => (
                  <Space key={key} align="baseline" wrap>
                    <Form.Item name={[name, "serial"]} label={t("rmaEvidence.serialNumbers")} rules={[{ required: true, whitespace: true }]}>
                      <Input maxLength={200} />
                    </Form.Item>
                    <Form.Item name={[name, "shipment"]} label={t("impact.shipment")}>
                      <Select allowClear style={{ minWidth: 190 }} options={shipments.map((shipment) => ({
                        value: shipment.shipment_id,
                        label: `${shipment.shipment_date} · ${shipment.quantity} · ${shipment.shipment_id.slice(0, 8)}`,
                      }))} />
                    </Form.Item>
                    <Button onClick={() => remove(name)}>{t("impact.removeUnit")}</Button>
                  </Space>
                ))}
                <Button onClick={() => add()}>{t("impact.addUnit")}</Button>
              </>
            )}
          </Form.List>
        </Form>
      </Modal>
    </DataCard>
  );
}
