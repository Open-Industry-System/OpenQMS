import { useState } from "react";
import { App, Button, DatePicker, Form, Input, InputNumber, Modal, Select, Space } from "antd";
import { isAxiosError } from "axios";
import type { Dayjs } from "dayjs";
import { useTranslation } from "react-i18next";
import { recordRMAEvidence, type RMAEvidenceOperation } from "../../api/customerQuality";
import { DataCard } from "../../components/design";
import { usePermission } from "../../hooks/usePermission";
import type { RMADetail } from "../../types";

type Command = Exclude<RMAEvidenceOperation, `analysis/${string}/deliveries`> | "analysis-delivery";
type EvidenceForm = Record<string, unknown> & {
  analysis_id?: string;
  decision_reference?: string;
  serial_numbers?: string[];
  raw_values?: string[];
  requested_at?: Dayjs;
  executed_at?: Dayjs;
  recorded_at?: Dayjs;
  handed_over_at?: Dayjs;
  delivered_at?: Dayjs;
};

const dispositionMethods = ["scrap", "retain_sample", "return_to_customer", "rework", "replace"];

export default function RMAWorkflowPanel({ record, reload }: { record: RMADetail; reload: () => Promise<void> }) {
  const { t } = useTranslation("customerQuality");
  const { t: tc } = useTranslation("common");
  const { message } = App.useApp();
  const { canApprove, canCreate, canEdit } = usePermission();
  const [form] = Form.useForm<EvidenceForm>();
  const [command, setCommand] = useState<Command>();
  const [saving, setSaving] = useState(false);
  const mode = Form.useWatch("execution_mode", form);
  const approvalRef = Form.useWatch("decision_reference", form);
  const approval = record.disposition_approvals.find((row) => row.decision_reference === approvalRef);
  const quality = canApprove("customer_quality");
  const warehouse = canEdit("erp");
  const open = !["closed", "cancelled"].includes(record.status);
  const allow = {
    quarantine: open && warehouse && record.units.length > 0,
    "inventory-acknowledgements": open && warehouse && record.quarantine_requests.some((item) => item.execution_mode === "integrated"),
    "lab-transfers": open && warehouse && record.units.some((unit) => unit.quarantine_label),
    analysis: open && record.status === "analysis" && canCreate("customer_quality"),
    "analysis-delivery": quality && record.analysis_records.length > 0,
    "responsibility-decisions": open && quality && ["analysis", "action_pending"].includes(record.status) && record.units.length > 0,
    "disposition-approvals": open && quality && record.status === "action_pending" && record.units.length > 0,
    dispositions: open && warehouse && record.disposition_approvals.length > 0,
    "compensation-records": open && quality,
  } satisfies Record<Command, boolean>;

  const label = (key: string) => t(`rmaWorkflow.fields.${key}`);
  const textField = (name: string, required = true) => (
    <Form.Item name={name} label={label(name)} rules={required ? [{ required: true, whitespace: true }] : []}>
      <Input maxLength={200} />
    </Form.Item>
  );
  const explanation = (name: string) => (
    <Form.Item name={name} label={label(name)} rules={[{ required: true, whitespace: true }]}>
      <Input.TextArea maxLength={2000} />
    </Form.Item>
  );
  const timestamp = (name: string) => (
    <Form.Item key={name} name={name} label={label(name)} rules={[{ required: true }]} preserve={false}>
      <DatePicker showTime />
    </Form.Item>
  );
  const choose = (name: string, values: string[], required = true) => (
    <Form.Item name={name} label={label(name)} rules={required ? [{ required: true }] : []}>
      <Select allowClear={!required} options={values.map((value) => ({
        value, label: t(`rmaWorkflow.values.${value}`, { defaultValue: value }),
      }))} />
    </Form.Item>
  );
  const serials = (required = true, values = record.units.map((unit) => unit.serial_number)) => (
    <Form.Item name="serial_numbers" label={t("rmaEvidence.serialNumbers")}
      rules={required ? [{ required: true, type: "array", min: 1 }] : []}>
      <Select mode="multiple" options={values.map((value) => ({ label: value, value }))} />
    </Form.Item>
  );
  const report = (required: boolean) => (
    <Form.Item name="analysis_id" label={label("analysis_id")} rules={[{ required }]}>
      <Select allowClear={!required} options={record.analysis_records.map((entry) => ({
        value: entry.analysis_id, label: `V${entry.version} · ${entry.evidence_reference}`,
      }))} />
    </Form.Item>
  );

  async function save(values: EvidenceForm) {
    if (!command || saving) return;
    const { requested_at, executed_at, handed_over_at, delivered_at, recorded_at, ...payload } = values;
    const timestamps = {
      requested_at: requested_at?.format(), executed_at: executed_at?.format(), handed_over_at: handed_over_at?.format(),
      delivered_at: delivered_at?.format(), recorded_at: recorded_at?.format(),
    };
    setSaving(true);
    try {
      if (command === "analysis-delivery") {
        const row = record.analysis_records.find((item) => item.analysis_id === values.analysis_id);
        if (!row) return;
        await recordRMAEvidence(record.rma_id, `analysis/${row.analysis_id}/deliveries`, {
          audience: payload.audience, receipt_reference: payload.receipt_reference,
          delivered_at: timestamps.delivered_at, version: row.version, mode: "reference_only",
        });
      } else {
        const body: Record<string, unknown> = { ...payload, ...timestamps };
        if (command === "analysis") {
          body.serial_numbers = values.serial_numbers ?? [];
          body.raw_values = values.raw_values ?? [];
        }
        if (command === "disposition-approvals" || command === "dispositions") {
          body.quantity = values.serial_numbers?.length;
          if (command === "dispositions") body.method = approval?.method;
        }
        await recordRMAEvidence(record.rma_id, command, body);
      }
      setCommand(undefined);
      await reload();
      message.success(tc("messages.saveSuccess", "已保存"));
    } catch (error) {
      const detail: unknown = isAxiosError(error) ? error.response?.data?.detail : undefined;
      message.error(typeof detail === "string" ? detail : tc("messages.operationFailed", "操作失败"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <DataCard title={t("rmaWorkflow.title")}>
      <Space wrap size="large">
        <p>{t("rmaWorkflow.quarantined")}：{record.inventory.quarantined_qty ?? "—"}</p>
        <p>{t("rmaWorkflow.pending")}：{record.inventory.pending_confirmation_qty}</p>
        <p>{t("rmaWorkflow.disposed")}：{record.disposed_qty}</p>
        <p>{t("rmaWorkflow.compensated")}：{record.compensated_qty}</p>
      </Space>
      <Space wrap>
        {(Object.keys(allow) as Command[]).filter((action) => allow[action]).map((action) => (
          <Button key={action} onClick={() => { form.resetFields(); setCommand(action); }}>
            {t(`rmaWorkflow.actions.${action}`)}
          </Button>
        ))}
      </Space>
      <ul>
        {record.units.map((unit) => unit.location && (
          <li key={unit.serial_number}>{unit.serial_number} · {unit.location}{unit.quarantine_label && ` · ${unit.quarantine_label}`}</li>
        ))}
        {record.lab_transfers.map((entry) => <li key={entry.reference}>{entry.reference} · {entry.destination} · {entry.serial_numbers.join("、")}</li>)}
        {record.analysis_records.map((entry) => (
          <li key={entry.analysis_id}>V{entry.version} · {entry.evidence_reference} · {t(`rmaWorkflow.values.${entry.outcome}`)} · {entry.follow_up}
            {entry.deliveries.map((receipt) => <span key={receipt.receipt_reference}> · {receipt.receipt_reference}</span>)}
          </li>
        ))}
        {record.responsibility_decisions.map((entry) => (
          <li key={entry.decision_id}>{entry.evidence_reference} · {t(`responsibility.${entry.responsibility}`)} · {entry.serial_numbers.join("、")}</li>
        ))}
        {record.dispositions.map((entry) => (
          <li key={entry.execution_reference}>{entry.execution_reference} · {t(`rmaWorkflow.values.${entry.method}`)} · {entry.serial_numbers.join("、")}</li>
        ))}
        {record.closure && <li>{record.closure.conclusion} · {[...record.closure.receipt_references, ...record.closure.disposition_references].join("、")}</li>}
      </ul>
      <Modal title={command && t(`rmaWorkflow.actions.${command}`)} open={!!command} forceRender
        onCancel={() => setCommand(undefined)} onOk={() => form.submit()} confirmLoading={saving}>
        <Form form={form} layout="vertical" preserve={false} onFinish={save}>
          {command === "quarantine" && <>{serials()}{textField("location")}{textField("label")}{textField("execution_reference")}
            {choose("execution_mode", ["manual", "integrated"])}
            {mode && timestamp(mode === "manual" ? "executed_at" : "requested_at")}</>}
          {command === "inventory-acknowledgements" && <>
            {choose("execution_reference", record.quarantine_requests.filter((row) => row.execution_mode === "integrated")
              .map((row) => row.execution_reference))}
            {textField("acknowledgement_id")}{choose("status", ["succeeded", "failed", "timed_out"])}{timestamp("recorded_at")}</>}
          {command === "lab-transfers" && <>{serials(true, record.units.filter((unit) => unit.quarantine_label).map((unit) => unit.serial_number))}
            {textField("destination")}{textField("reference")}{timestamp("handed_over_at")}</>}
          {command === "analysis" && <>{explanation("observed_symptom")}{serials(false)}{explanation("condition")}{explanation("method")}
            <Form.Item name="origin" label={t("impact.origin")}>
              <Select allowClear options={["incoming", "field"].map((value) => ({ value, label: t(`impact.${value}`) }))} />
            </Form.Item>
            <Form.Item name="raw_values" label={label("raw_values")}><Select mode="tags" /></Form.Item>
            {choose("outcome", ["reproduced", "no_fault_found", "insufficient_data"])}{explanation("follow_up")}{textField("evidence_reference")}</>}
          {command === "analysis-delivery" && <>{report(true)}{choose("audience", ["customer", "internal"])}
            {textField("receipt_reference")}{timestamp("delivered_at")}</>}
          {command === "responsibility-decisions" && <>
            <Form.Item name="responsibility" label={label("responsibility")} rules={[{ required: true }]}>
              <Select options={["internal", "supplier", "transport", "customer_misuse", "unknown"].map((value) => ({
                value, label: t(`responsibility.${value}`),
              }))} />
            </Form.Item>
            {serials()}{report(false)}{explanation("evidence")}{textField("evidence_reference")}
            {textField("follow_up_owner_id")}{textField("follow_up_reference", false)}
            <Form.Item name="supersedes_decision_id" label={label("supersedes_decision_id")}>
              <Select allowClear options={record.responsibility_decisions.map((row) => ({ value: row.decision_id, label: row.evidence_reference }))} />
            </Form.Item>
          </>}
          {command === "disposition-approvals" && <>{textField("decision_reference")}{choose("method", dispositionMethods)}{serials()}</>}
          {command === "dispositions" && <>
            {choose("decision_reference", record.disposition_approvals.map((row) => row.decision_reference))}
            {approval && serials(true, approval.serial_numbers)}
            {textField("execution_reference")}{timestamp("executed_at")}
            {approval?.method === "retain_sample" && <>{textField("location")}{textField("custodian_id")}</>}
          </>}
          {command === "compensation-records" && <>{textField("decision_reference")}{textField("execution_reference")}
            <Form.Item name="quantity" label={label("quantity")} rules={[{ required: true }]}>
              <InputNumber min={1} max={record.requested_qty} precision={0} />
            </Form.Item></>}
        </Form>
      </Modal>
    </DataCard>
  );
}
