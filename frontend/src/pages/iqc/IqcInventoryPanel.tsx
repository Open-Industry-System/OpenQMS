import { useState } from "react";
import { Alert, App, Button, Descriptions, Form, Input, InputNumber, Modal, Select, Space, Table } from "antd";
import { useTranslation } from "react-i18next";
import { recordInspectionInventory } from "../../api/iqc";
import { DataCard } from "../../components/design";
import { usePermission } from "../../hooks/usePermission";
import type { IqcDispositionState, IqcInspectionDetail, IqcReleaseState } from "../../types";
import IqcConcessionModal from "./IqcConcessionModal";

type Action = { kind: "release" | "hold" | "disposition" }
  | { kind: "releaseReceipt"; release: IqcReleaseState }
  | { kind: "dispositionReceipt"; disposition: IqcDispositionState };

interface InventoryForm {
  quantity: number;
  reason: string;
  reference: string;
  type: IqcDispositionState["type"];
  mode: IqcReleaseState["execution_mode"];
  event_id: string;
  status: "succeeded" | "failed" | "timeout";
}

export default function IqcInventoryPanel({ inspection, reload }: {
  inspection: IqcInspectionDetail;
  reload: () => Promise<void>;
}) {
  const { t } = useTranslation("iqc");
  const { message } = App.useApp();
  const { canApprove, canEdit } = usePermission();
  const [form] = Form.useForm<InventoryForm>();
  const [action, setAction] = useState<Action | null>(null);
  const [requestKey, setRequestKey] = useState("");
  const [saving, setSaving] = useState(false);
  const [approvingConcession, setApprovingConcession] = useState(false);
  const { concession, containment, dispositions, release } = inspection;
  const releaseReview = inspection.release_review_required;
  const warehouse = canEdit("erp");
  const approver = canApprove("iqc");
  const formalDecision = ["judged", "closed", "completed"].includes(inspection.status);
  const lotNo = inspection.lot_no;
  const concessionAvailable = concession && concession.remaining_quantity > 0
    && concession.valid_until >= new Date().toISOString().slice(0, 10);
  const rejected = inspection.status === "judged" && inspection.inspection_result === "rejected";

  const open = (next: Action) => {
    form.resetFields();
    setRequestKey(crypto.randomUUID());
    setAction(next);
  };

  const submit = async (values: InventoryForm) => {
    if (!action || !lotNo || saving) return;
    const id = inspection.inspection_id;
    setSaving(true);
    try {
      if (action.kind === "release") {
        await recordInspectionInventory(id, "release", {
          lot_no: lotNo, release_quantity: values.quantity, execution_mode: values.mode,
          authorization_id: concession?.authorization_id,
        }, requestKey);
      } else if (action.kind === "hold") {
        await recordInspectionInventory(id, "hold", {
          lot_no: lotNo, quantity: values.quantity, reason: values.reason,
        }, requestKey);
      } else if (action.kind === "disposition") {
        await recordInspectionInventory(id, "dispositions", {
          lot_no: lotNo, quantity: values.quantity, reason: values.reason, type: values.type, reference: values.reference,
        }, requestKey);
      } else if (action.kind === "releaseReceipt") {
        await recordInspectionInventory(id, `release/${action.release.release_id}/receipts`, {
          lot_no: lotNo, release_quantity: action.release.requested_quantity, connection_id: action.release.connection_id,
          status: values.status, event_id: values.event_id,
        }, requestKey);
      } else if (action.kind === "dispositionReceipt") {
        await recordInspectionInventory(id, `dispositions/${action.disposition.disposition_id}/receipts`, {
          lot_no: lotNo, quantity: action.disposition.quantity, reference: values.reference,
          status: values.status, event_id: values.event_id,
        }, requestKey);
      }
      setAction(null);
      await reload();
    } catch (error) {
      const detail: unknown = (error as { response?: { data?: { detail?: unknown } } }).response?.data?.detail;
      message.error(typeof detail === "string" ? detail : t("inventory.saveFailed"));
    } finally {
      setSaving(false);
    }
  };

  const recordingReceipt = action?.kind === "releaseReceipt" || action?.kind === "dispositionReceipt";
  const types = ["return", "scrap", "sort", "rework"] as const;
  return <DataCard title={t("inventory.title")}>
    {releaseReview && <Alert type="warning" showIcon message={t("history.releaseReviewRequired")} style={{ marginBottom: 12 }} />}
    <Descriptions bordered column={2} size="small">
      <Descriptions.Item label={t("inventory.title")}>{t(`inventory.states.${containment.state}`)}</Descriptions.Item>
      <Descriptions.Item label={t("inventory.availableQuantity")}>{containment.available_quantity}</Descriptions.Item>
      <Descriptions.Item label={t("inventory.controlledQuantity")}>{containment.quantity ?? "—"}</Descriptions.Item>
      <Descriptions.Item label={t("inventory.location")}>{containment.location_code ?? "—"}</Descriptions.Item>
      {!!containment.container_ids.length && <Descriptions.Item label={t("inventory.containers")} span={2}>
        {containment.container_ids.join("、")}
      </Descriptions.Item>}
      {!!containment.work_order_numbers.length && <Descriptions.Item label={t("inventory.workOrders")}>
        {containment.work_order_numbers.join("、")}
      </Descriptions.Item>}
      {!!containment.shipment_numbers.length && <Descriptions.Item label={t("inventory.shipments")}>
        {containment.shipment_numbers.join("、")}
      </Descriptions.Item>}
      {!!release?.receipt_reference && <Descriptions.Item label={t("inventory.receiptReference")}>
        {release.receipt_reference}
      </Descriptions.Item>}
    </Descriptions>
    {concession && <Descriptions title={t("concession.title")} bordered column={2} size="small" style={{ marginTop: 16 }}>
      <Descriptions.Item label={t("concession.approvedQuantity")}>{concession.approved_quantity}</Descriptions.Item>
      <Descriptions.Item label={t("concession.releasedQuantity")}>{concession.released_quantity}</Descriptions.Item>
      <Descriptions.Item label={t("concession.remainingQuantity")}>{concession.remaining_quantity}</Descriptions.Item>
      <Descriptions.Item label={t("concession.validUntil")}>{concession.valid_until}</Descriptions.Item>
      <Descriptions.Item label={t("concession.markingReference")}>{concession.marking_reference}</Descriptions.Item>
      <Descriptions.Item label={t("concession.purpose")}>{concession.purpose}</Descriptions.Item>
      {concession.customer_approval_reference && <Descriptions.Item label={t("concession.customerApprovalReference")}>
        {concession.customer_approval_reference}
      </Descriptions.Item>}
    </Descriptions>}
    <Space wrap style={{ margin: "12px 0" }}>
      {lotNo && warehouse && !releaseReview && formalDecision && (inspection.inspection_result === "accepted" || concessionAvailable)
        && !!containment.quantity && release?.state !== "pending_confirmation" && release?.state !== "superseded"
        && <Button onClick={() => open({ kind: "release" })}>{t("inventory.release")}</Button>}
      {lotNo && approver && !releaseReview && release?.state === "pending_confirmation" && release.connection_id
        && <Button onClick={() => open({ kind: "releaseReceipt", release })}>{t("inventory.releaseReceipt")}</Button>}
      {lotNo && approver && release?.state !== "superseded" && !!inspection.lot_qty
        && <Button onClick={() => open({ kind: "hold" })}>{t("inventory.hold")}</Button>}
      {lotNo && approver && rejected && !releaseReview && !!containment.quantity
        && <Button onClick={() => open({ kind: "disposition" })}>{t("inventory.disposition")}</Button>}
      {lotNo && approver && rejected && !releaseReview && !concession && !!containment.quantity
        && <Button disabled={!inspection.part_revision} title={!inspection.part_revision ? t("concession.revisionRequired") : undefined}
          onClick={() => setApprovingConcession(true)}>{t("actions.approveConcession")}</Button>}
    </Space>
    {!!dispositions.length && <Table<IqcDispositionState> size="small" pagination={false} rowKey="disposition_id"
      dataSource={dispositions} columns={[
        { title: t("inventory.dispositionType"), dataIndex: "type", render: (type) => t(`inventory.types.${type}`) },
        { title: t("inventory.quantity"), dataIndex: "quantity" },
        { title: t("inventory.executedQuantity"), dataIndex: "executed_quantity" },
        { title: t("inventory.reference"), dataIndex: "reference" },
        { title: t("inventory.title"), dataIndex: "state", render: (state) => t(`inventory.states.${state}`) },
        { key: "receipt", render: (_, disposition) => warehouse && !releaseReview && disposition.state === "pending_confirmation" && (
          <Button onClick={() => open({ kind: "dispositionReceipt", disposition })}>{t("inventory.dispositionReceipt")}</Button>
        ) },
      ]} />}
    <Modal open={action !== null} title={action ? t(`inventory.${action.kind}`) : ""}
      onOk={() => form.submit()} onCancel={() => setAction(null)} confirmLoading={saving} destroyOnHidden>
      <Form form={form} layout="vertical" onFinish={submit} initialValues={{ mode: "local", status: "succeeded" }}>
        {!recordingReceipt && <Form.Item name="quantity" label={t("inventory.quantity")} rules={[{ required: true }]}>
          <InputNumber min={1} precision={0} max={action?.kind === "release" && concession
            ? concession.remaining_quantity : inspection.lot_qty ?? undefined} />
        </Form.Item>}
        {action?.kind === "release" && <Form.Item name="mode" label={t("inventory.executionMode")} rules={[{ required: true }]}>
          <Select options={[{ value: "local", label: t("inventory.local") }, { value: "erp", label: t("inventory.erp") }]} />
        </Form.Item>}
        {(action?.kind === "hold" || action?.kind === "disposition") && <Form.Item name="reason" label={t("inventory.reason")} rules={[{ required: true, whitespace: true }]}>
          <Input.TextArea maxLength={2000} />
        </Form.Item>}
        {action?.kind === "disposition" && <Form.Item name="type" label={t("inventory.dispositionType")} rules={[{ required: true }]}>
          <Select options={types.map((value) => ({ value, label: t(`inventory.types.${value}`) }))} />
        </Form.Item>}
        {(action?.kind === "disposition" || action?.kind === "dispositionReceipt") && <Form.Item name="reference"
          label={t("inventory.reference")} rules={[{ required: action.kind === "disposition", whitespace: true }]}>
          <Input maxLength={150} />
        </Form.Item>}
        {recordingReceipt && <>
          <Form.Item name="event_id" label={t("inventory.receiptReference")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={150} />
          </Form.Item>
          <Form.Item name="status" label={t("inventory.receiptStatus")} rules={[{ required: true }]}>
            <Select options={["succeeded", "failed", "timeout"].map((value) => ({ value, label: t(`inventory.states.${value}`) }))} />
          </Form.Item>
        </>}
      </Form>
    </Modal>
    {approvingConcession && <IqcConcessionModal inspection={inspection}
      onClose={() => setApprovingConcession(false)} reload={reload} />}
  </DataCard>;
}
