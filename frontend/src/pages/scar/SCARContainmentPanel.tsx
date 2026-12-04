import { useState } from "react";
import { Alert, Button, Collapse, DatePicker, Descriptions, Form, Input, InputNumber, Modal, Select, Space, Tag } from "antd";
import dayjs, { type Dayjs } from "dayjs";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";
import type { SCARContainmentOutcome, SCARContainmentSubmission, SCARStockPosition, SCARTransitionRequest, SupplierSCAR } from "../../types";
import DataCard from "../../components/design/DataCard";
import { formalIssuedVersions } from "./issuedVersions";

const positions: SCARStockPosition[] = ["supplier_stock", "in_transit", "receiving_stock", "already_used"];
const outcomes: SCARContainmentOutcome[] = ["stopped", "held", "sorted", "conforming", "returned", "scrapped", "reworked"];
type ContainmentForm = Omit<SCARContainmentSubmission, "executed_at" | "evidence_refs"> & {
  executed_at?: Dayjs;
  evidence_refs?: string;
};

interface Props {
  scar: SupplierSCAR;
  canRecord: boolean;
  canViewIQC: boolean;
  pending: boolean;
  onRecordReply: () => void;
  onTransition: (request: SCARTransitionRequest) => Promise<boolean>;
}

export default function SCARContainmentPanel({ scar, canRecord, canViewIQC, pending, onRecordReply, onTransition }: Props) {
  const { t } = useTranslation("scar");
  const [open, setOpen] = useState(false);
  const latest = scar.containment;
  const receipt = scar.stage_receipts?.find(record => record.stage === "containment");
  const issued = !!formalIssuedVersions(scar).length;
  const sourceIds = Array.from(new Set([
    ...(scar.source_type === "iqc" && scar.source_id ? [scar.source_id] : []),
    ...(issued ? scar.evidence_refs?.filter(ref => /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(ref)) ?? [] : []),
  ]));
  if (!sourceIds.length || (!receipt && scar.status !== "in_progress")) return null;
  const maySupplement = canRecord && receipt && ["in_progress", "responded", "verified"].includes(scar.status);
  const recordHistory = scar.containment_history ?? [];
  const save = async (values: ContainmentForm) => {
    const { executed_at, evidence_refs, ...fields } = values;
    const affected_positions = Object.fromEntries(positions.map(position =>
      [position, values.affected_positions?.[position] ?? null],
    )) as SCARContainmentSubmission["affected_positions"];
    if (await onTransition({
      action: "record_containment_supplement",
      expected_containment_version: latest?.version,
      containment: {
        ...fields, affected_positions, dispositions: values.dispositions ?? [],
        executed_at: executed_at?.toISOString(),
        evidence_refs: (evidence_refs ?? "").split(/\r?\n/).map(ref => ref.trim()).filter(Boolean),
      },
    })) setOpen(false);
  };

  return (
    <DataCard title={t("containment.title")}>
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        {!receipt && <Alert type="info" message={t("containment.awaitingReply")} />}
        {!receipt && !issued && canRecord && (
          <Button onClick={onRecordReply}>{t("containment.recordReply")}</Button>
        )}
        {receipt && !receipt.has_evidence && (
          <Alert showIcon type="warning" message={t("containment.pending")} description={
            latest?.pending_checks.length ? (
              <ul>{latest.pending_checks.map(check => <li key={check}>{t(`containment.checks.${check}`)}</li>)}</ul>
            ) : t(latest ? "containment.otherLotsPending" : "containment.noneRecorded")
          } />
        )}
        {receipt?.has_evidence && <Tag color="success">{t("containment.confirmed")}</Tag>}
        {recordHistory.length > 0 && <Collapse key={latest?.version} defaultActiveKey={[String(latest?.version)]} items={
          [...recordHistory].reverse().map(record => ({
            key: String(record.version),
            label: t("containment.version", { version: record.version, lot: record.lot_no }),
            children: <Descriptions column={2} size="small" bordered>
              <Descriptions.Item label={t("containment.source")}>
                {canViewIQC ? <Link to={`/iqc/inspections/${record.source_inspection_id}`}>{record.source_inspection_no}</Link> : record.source_inspection_no}
              </Descriptions.Item>
              <Descriptions.Item label={t("containment.sourceQuantity")}>{record.source_received_quantity ?? "—"}</Descriptions.Item>
              {positions.map(position => <Descriptions.Item key={position} label={t(`containment.positions.${position}`)}>
                {record.affected_positions[position] ?? t("containment.unknown")}
              </Descriptions.Item>)}
              <Descriptions.Item label={t("containment.executedAt")}>
                {record.executed_at ? new Date(record.executed_at).toLocaleString() : "—"}
              </Descriptions.Item>
              <Descriptions.Item label={t("containment.responsible")}>{record.responsible_person ?? "—"}</Descriptions.Item>
              <Descriptions.Item label={t("reply.recorder")}>
                {record.recorded_by_name ?? record.recorded_by} · {new Date(record.recorded_at).toLocaleString()}
              </Descriptions.Item>
              <Descriptions.Item label={t("containment.evidenceRefs")}>{record.evidence_refs.join("，") || "—"}</Descriptions.Item>
              <Descriptions.Item label={t("containment.dispositions")} span={2}>
                {record.dispositions.length ? <ul>{record.dispositions.map((row, index) => <li key={index}>
                  {t(`containment.positions.${row.position}`)} · {t(`containment.outcomes.${row.result}`)} · {row.quantity} · {row.reference ?? "—"}
                </li>)}</ul> : "—"}
                {record.dispositions.some(row => row.result === "conforming") && t("containment.conformingNote")}
              </Descriptions.Item>
              <Descriptions.Item label={t("containment.iqcReceipts")} span={2}>
                {record.confirmed_iqc_dispositions.length ? <ul>{record.confirmed_iqc_dispositions.map(proof => (
                  <li key={proof.disposition_id}>{proof.reference} · {proof.receipt_reference} · {proof.quantity} · {new Date(proof.confirmed_at).toLocaleString()}</li>
                ))}</ul> : "—"}
              </Descriptions.Item>
              {record.pending_checks.length > 0 && <Descriptions.Item label={t("containment.pending")} span={2}>
                {record.pending_checks.map(check => t(`containment.checks.${check}`)).join("；")}
              </Descriptions.Item>}
            </Descriptions>,
          }))
        } />}
        {maySupplement && <Button onClick={() => setOpen(true)}>{t("containment.supplement")}</Button>}
      </Space>
      {open && <ContainmentDialog onCancel={() => setOpen(false)} pending={pending} onSave={save}
        options={sourceIds.map(id => ({ value: id, label: id === latest?.source_inspection_id ? latest.source_inspection_no : id }))}
        initialValues={{
            source_inspection_id: latest?.source_inspection_id ?? (sourceIds.length === 1 ? sourceIds[0] : undefined),
            lot_no: latest?.lot_no ?? (scar.lot_numbers?.length === 1 ? scar.lot_numbers[0] : undefined),
            affected_positions: latest?.affected_positions, dispositions: latest?.dispositions ?? [],
            executed_at: latest?.executed_at ? dayjs(latest.executed_at) : undefined,
            responsible_person: latest?.responsible_person, evidence_refs: latest?.evidence_refs.join("\n"),
        }} />}
    </DataCard>
  );
}

interface ContainmentDialogProps {
  options: { value: string; label: string }[];
  initialValues: Partial<ContainmentForm>;
  pending: boolean;
  onSave: (values: ContainmentForm) => Promise<void>;
  onCancel: () => void;
}

function ContainmentDialog({ options, initialValues, pending, onSave, onCancel }: ContainmentDialogProps) {
  const { t } = useTranslation("scar");
  const [form] = Form.useForm<ContainmentForm>();
  return (
    <Modal open title={t("containment.supplement")} onCancel={onCancel} onOk={() => form.submit()} confirmLoading={pending}>
        <Form form={form} name="scar-containment" layout="vertical" onFinish={onSave} initialValues={initialValues}>
          <Form.Item name="source_inspection_id" label={t("containment.source")} rules={[{ required: true }]}>
            <Select virtual={false} onChange={() => form.setFieldsValue({
              lot_no: "", affected_positions: { supplier_stock: null, in_transit: null, receiving_stock: null, already_used: null },
              dispositions: [], executed_at: undefined, responsible_person: "", evidence_refs: "",
            })} options={options} />
          </Form.Item>
          <Form.Item name="lot_no" label={t("containment.lot")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={500} />
          </Form.Item>
          <p>{t("containment.unknownHint")}</p>
          {positions.map(position => <Form.Item key={position} name={["affected_positions", position]} label={t(`containment.positions.${position}`)}>
            <InputNumber min={0} precision={0} />
          </Form.Item>)}
          <Form.List name="dispositions">{(rows, { add, remove }) => (
            <>
              {rows.map(({ name, key }) => <div key={key}>
                <Form.Item name={[name, "position"]} label={t("containment.position")} rules={[{ required: true }]}>
                  <Select virtual={false} options={positions.map(value => ({ value, label: t(`containment.positions.${value}`) }))} />
                </Form.Item>
                <Form.Item name={[name, "result"]} label={t("containment.outcome")} rules={[{ required: true }]}>
                  <Select virtual={false} options={outcomes.map(value => ({ value, label: t(`containment.outcomes.${value}`) }))} />
                </Form.Item>
                <Form.Item name={[name, "quantity"]} label={t("containment.quantity")} rules={[{ required: true }]}>
                  <InputNumber min={1} precision={0} />
                </Form.Item>
                <Form.Item name={[name, "reference"]} label={t("containment.reference")}><Input maxLength={500} /></Form.Item>
                <Button onClick={() => remove(name)}>{t("containment.removeDisposition")}</Button>
              </div>)}
              <Form.Item><Button onClick={() => add()}>{t("containment.addDisposition")}</Button></Form.Item>
            </>
          )}</Form.List>
          <Form.Item name="executed_at" label={t("containment.executedAt")}><DatePicker showTime format="YYYY-MM-DD HH:mm" /></Form.Item>
          <Form.Item name="responsible_person" label={t("containment.responsible")}><Input maxLength={500} /></Form.Item>
          <Form.Item name="evidence_refs" label={t("containment.evidenceRefs")}>
            <Input.TextArea rows={3} placeholder={t("reply.evidencePlaceholder")} />
          </Form.Item>
        </Form>
    </Modal>
  );
}
