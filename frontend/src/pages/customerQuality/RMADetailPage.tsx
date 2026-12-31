import { useEffect, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { App, Button, Form, Input, InputNumber, Modal, Space } from "antd";
import { isAxiosError } from "axios";
import { useTranslation } from "react-i18next";
import {
  cancelRMA,
  closeRMA,
  getRMARecord,
  linkRMACAPA,
  linkRMAComplaint,
  linkRMAFMEA,
  markRMAActionPending,
  startRMAAnalysis,
  updateRMARecord,
  type RMAClosurePayload,
  type RMACancellationPayload,
} from "../../api/customerQuality";
import type { RMADetail, RMARecord } from "../../types";
import { usePermission } from "../../hooks/usePermission";
import { DataCard, PageShell, StatusBadge } from "../../components/design";
import "./customerQuality.css";
import RMAReceiptPanel from "./RMAReceiptPanel";
import RMAWorkflowPanel from "./RMAWorkflowPanel";
import CloseoutDownloadButton from "./CloseoutDownloadButton";

const rmaStatusVariant = (status: string) => {
  switch (status) {
    case "closed":
      return "closed";
    case "cancelled":
      return "reject";
    case "open":
    case "analysis":
    case "action_pending":
    default:
      return "pending";
  }
};

export default function RMADetailPage() {
  const { t } = useTranslation("customerQuality");
  const { t: tc } = useTranslation("common");
  const { message } = App.useApp();
  const { id } = useParams();
  const navigate = useNavigate();
  const [form] = Form.useForm();
  const [linkForm] = Form.useForm();
  const [closeForm] = Form.useForm<RMAClosurePayload>();
  const [cancelForm] = Form.useForm<RMACancellationPayload>();
  const [data, setData] = useState<RMADetail | null>(null);
  const [_loading, setLoading] = useState(false);
  const [showCloseForm, setShowCloseForm] = useState(false);
  const [closing, setClosing] = useState(false);
  const [showCancellation, setShowCancellation] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const { canView, canEdit, canApprove } = usePermission();
  const canUpdateLinks = !!data && data.rma_id === id && canEdit("customer_quality")
    && !["closed", "cancelled"].includes(data.status);
  const formalClosure = !!data && (data.receipts.length > 0 || !!data.authorization || data.analysis_records.length > 0
    || data.responsibility_decisions.length > 0 || data.dispositions.length > 0);

  const load = async () => {
    if (!id) return;
    setLoading(true);
    try {
      const rma = await getRMARecord(id);
      setData(rma);
      form.setFieldsValue({
        ...rma,
      });
      linkForm.setFieldsValue({
        complaint_id: rma.complaint_id,
        capa_ref_id: rma.capa_ref_id,
        fmea_ref_id: rma.fmea_ref_id,
      });
    } catch {
      message.error(t("messages.rmaLoadFailed", "RMA 加载失败"));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { load(); // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);

  const save = async (values: Record<string, unknown>) => {
    if (!id) return;
    try {
      await updateRMARecord(id, values);
      await load();
      message.success(tc("messages.saveSuccess", "已保存"));
    } catch {
      message.error(tc("messages.saveFailed", "保存失败"));
    }
  };

  const runAction = async (action: () => Promise<RMARecord>, success: string) => {
    try {
      await action();
      message.success(success);
      await load();
    } catch {
      message.error(tc("messages.operationFailed", "操作失败"));
    }
  };

  const handleClose = async (values: RMAClosurePayload) => {
    if (!data || closing) return;
    setClosing(true);
    try {
      await closeRMA(data.rma_id, formalClosure ? { conclusion: values.conclusion } : values);
      await load();
      setShowCloseForm(false);
      closeForm.resetFields();
      message.success(t("messages.closed", "已关闭"));
    } catch (error) {
      const detail: unknown = isAxiosError(error) ? error.response?.data?.detail : undefined;
      message.error(typeof detail === "string" ? detail : tc("messages.operationFailed", "操作失败"));
    } finally {
      setClosing(false);
    }
  };

  const handleCancellation = async (values: RMACancellationPayload) => {
    if (!data || cancelling) return;
    setCancelling(true);
    try {
      await cancelRMA(data.rma_id, values);
      await load();
      setShowCancellation(false);
      cancelForm.resetFields();
      message.success(t("messages.cancelled", "已取消"));
    } catch (error) {
      const detail: unknown = isAxiosError(error) ? error.response?.data?.detail : undefined;
      message.error(typeof detail === "string" ? detail : tc("messages.operationFailed", "操作失败"));
    } finally {
      setCancelling(false);
    }
  };

  const handleLinks = async (values: { complaint_id?: string; capa_ref_id?: string; fmea_ref_id?: string }) => {
    if (!id || !canUpdateLinks) return;
    try {
      if (values.complaint_id) await linkRMAComplaint(id, values.complaint_id);
      if (canView("capa") && values.capa_ref_id) await linkRMACAPA(id, values.capa_ref_id);
      if (canView("fmea") && values.fmea_ref_id) await linkRMAFMEA(id, values.fmea_ref_id);
      message.success(t("messages.linksUpdated", "关联已更新"));
      await load();
    } catch {
      message.error(t("messages.linksUpdateFailed", "关联失败"));
    }
  };

  return (
    <PageShell
      title={
        <Space wrap>
          <Button onClick={() => navigate("/customer-quality")}>{tc("actions.back", "返回")}</Button>
          <span>{data?.rma_no || t("page.rmaDetailTitle", "RMA详情")}</span>
          {data && <StatusBadge status={rmaStatusVariant(data.status)}>{t(`status.rma.${data.status}`, data.status)}</StatusBadge>}
        </Space>
      }
      actions={
        data?.status === "closed" ? (
          <CloseoutDownloadButton collection="rma-records" id={data.rma_id} number={data.rma_no} />
        ) : canEdit('customer_quality') && data ? (
          <Space wrap>
            <Button onClick={() => runAction(() => startRMAAnalysis(data.rma_id), t("messages.analysisStarted", "已进入分析"))}>{t("actions.analyze", "分析")}</Button>
            <Button onClick={() => runAction(() => markRMAActionPending(data.rma_id), t("messages.markedActionPending", "已标记等待措施"))}>{t("actions.markActionPending", "等待措施")}</Button>
            {canApprove('customer_quality') && !data.received_date && ["open", "analysis"].includes(data.status) && (
              <Button onClick={() => setShowCancellation(true)}>{tc("actions.cancel", "取消")}</Button>
            )}
            {canApprove('customer_quality') && data.status === "action_pending" && (
              <Button type="primary" onClick={() => setShowCloseForm(true)}>{tc("actions.close", "关闭")}</Button>
            )}
          </Space>
        ) : null
      }
    >
      <div className="customer-quality-record">
        <DataCard title={t("form.rma.rmaNo", "RMA 信息")}>
          <Form form={form} layout="vertical" onFinish={save} disabled={!canEdit('customer_quality')}>
            <div className="customer-quality-fields">
              <Form.Item name="product_id" label={t("form.rma.productId", "产品号")}><Input disabled={!!(data?.authorization || data?.received_date)} /></Form.Item>
              <Form.Item name="batch_no" label={t("form.rma.batchNo", "批次号")}><Input disabled={!!(data?.authorization || data?.received_date)} /></Form.Item>
              <Form.Item name="serial_number" label={t("form.rma.serialNumber", "序列号")}><Input disabled={!!(data?.authorization || data?.received_date)} /></Form.Item>
              <Form.Item name="return_qty" label={t("form.rma.returnQty", "退货数量")}><InputNumber disabled={!!(data?.authorization || data?.received_date)} style={{ width: "100%" }} min={1} /></Form.Item>
              <Form.Item name="defect_type" label={t("form.rma.defectType", "不良类型")}><Input /></Form.Item>
              <Form.Item label={t("form.rma.responsibility", "责任判定")}>
                <span>{data?.responsibility ? t(`responsibility.${data.responsibility}`) : "—"}</span>
              </Form.Item>
              <Form.Item name="tracking_number" label={t("form.rma.trackingNumber", "物流单号")}><Input /></Form.Item>
              <Form.Item label={t("form.rma.receivedDate", "接收日期")}><span>{data?.received_date ?? "—"}</span></Form.Item>
            </div>
            <Form.Item name="analysis_result" label={t("form.rma.analysisResult", "分析结果")}><Input.TextArea rows={4} /></Form.Item>
            <Form.Item name="corrective_action" label={t("form.rma.correctiveAction", "纠正措施")}><Input.TextArea rows={4} /></Form.Item>
            {canEdit('customer_quality') && <Button type="primary" htmlType="submit">{tc("actions.save", "保存")}</Button>}
          </Form>
        </DataCard>
        <DataCard title={t("sections.linksAndEvidence", "关联与证据")}>
          <Form form={linkForm} layout="vertical" onFinish={handleLinks} disabled={!canUpdateLinks}>
            <Form.Item name="complaint_id" label={t("form.links.complaintId", "关联客诉 ID")}><Input /></Form.Item>
            {canView("capa") && (
              <Form.Item preserve={false} name="capa_ref_id" label={t("form.links.capaRefId", "关联 CAPA ID")}><Input /></Form.Item>
            )}
            {canView("fmea") && (
              <Form.Item preserve={false} name="fmea_ref_id" label={t("form.links.fmeaRefId", "关联 FMEA ID")}><Input /></Form.Item>
            )}
            {canUpdateLinks && <Button type="primary" htmlType="submit">{t("actions.updateLinks", "更新关联")}</Button>}
          </Form>
          <pre style={{ marginTop: 16, whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>
            {JSON.stringify(data?.attachments || [], null, 2)}
          </pre>
        </DataCard>
      </div>
      {data && <RMAReceiptPanel record={data} reload={load} />}
      {data && <RMAWorkflowPanel record={data} reload={load} />}
      <Modal
        title={t("form.rma.closure.title")}
        open={showCloseForm}
        onOk={() => closeForm.submit()}
        onCancel={() => {
          setShowCloseForm(false);
          closeForm.resetFields();
        }}
        okText={t("form.rma.closure.confirm")}
        confirmLoading={closing}
      >
        <Form form={closeForm} layout="vertical" onFinish={handleClose}>
          {!formalClosure && <>
          <Form.Item name="received_qty" label={t("form.rma.closure.receivedQty")} rules={[{ required: true }]}>
            <InputNumber min={1} precision={0} />
          </Form.Item>
          <Form.Item name="receipt_reference" label={t("form.rma.closure.receiptReference")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={200} />
          </Form.Item>
          <Form.Item name="disposed_qty" label={t("form.rma.closure.disposedQty")} rules={[{ required: true }]}>
            <InputNumber min={1} precision={0} />
          </Form.Item>
          <Form.Item name="disposition_reference" label={t("form.rma.closure.dispositionReference")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={200} />
          </Form.Item>
          </>}
          <Form.Item name="conclusion" label={t("form.rma.closure.conclusion")} rules={[{ required: true, whitespace: true }]}>
            <Input.TextArea rows={3} maxLength={2000} />
          </Form.Item>
        </Form>
      </Modal>
      <Modal open={showCancellation} title={t("evidence.rmaCancellation")} onOk={() => cancelForm.submit()}
        onCancel={() => { setShowCancellation(false); cancelForm.resetFields(); }} confirmLoading={cancelling}>
        <Form form={cancelForm} layout="vertical" onFinish={handleCancellation}>
          <Form.Item name="reason" label={t("evidence.reason")} rules={[{ required: true, whitespace: true }]}>
            <Input.TextArea maxLength={2000} />
          </Form.Item>
          <Form.Item name="customer_evidence_ref" label={t("evidence.customerCancellationRef")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={200} />
          </Form.Item>
          <Form.Item name="logistics_evidence_ref" label={t("evidence.logisticsCancellationRef")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={200} />
          </Form.Item>
        </Form>
      </Modal>
    </PageShell>
  );
}
