import { useCallback, useEffect, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { App, Button, DatePicker, Form, Input, InputNumber, Modal, Select, Space, Spin, Switch } from "antd";
import dayjs from "dayjs";
import { useTranslation } from "react-i18next";
import {
  cancelComplaint,
  createCAPAFromComplaint,
  getComplaint,
  linkComplaintCAPA,
  linkComplaintFMEA,
  markComplaintResponded,
  reopenComplaint,
  startComplaintInvestigation,
  updateComplaint,
  type ComplaintWithdrawal,
} from "../../api/customerQuality";
import type { CustomerComplaint, CustomerComplaintDetail } from "../../types";
import { useAuthStore } from "../../store/authStore";
import { usePermission } from "../../hooks/usePermission";
import SupplierBadge from "../../components/cross-links/SupplierBadge";
import RelatedFMEALink from "../../components/cross-links/RelatedFMEALink";
import { DataCard, PageShell, StatusBadge } from "../../components/design";
import "./customerQuality.css";
import ComplaintEvidencePanel from "./ComplaintEvidencePanel";
import CloseoutDownloadButton from "./CloseoutDownloadButton";
import ComplaintImpactPanel from "./ComplaintImpactPanel";
import ComplaintSchedulePanel from "./ComplaintSchedulePanel";

const severityVariant = (severity: string) => {
  switch (severity) {
    case "致命":
      return "fatal";
    case "严重":
      return "rework";
    case "一般":
    case "轻微":
    default:
      return "normal";
  }
};

const complaintStatusVariant = (status: string) => {
  switch (status) {
    case "closed":
      return "closed";
    case "cancelled":
      return "reject";
    case "open":
    case "investigating":
    case "responded":
    default:
      return "pending";
  }
};

export default function ComplaintDetailPage() {
  const { t } = useTranslation("customerQuality");
  const { t: tc } = useTranslation("common");
  const { message } = App.useApp();
  const { id } = useParams();
  const navigate = useNavigate();
  const _user = useAuthStore((s) => s.user);
  const [form] = Form.useForm();
  const [linkForm] = Form.useForm();
  const [decisionForm] = Form.useForm<ComplaintWithdrawal & { new_serial_numbers: string[] }>();
  const [data, setData] = useState<CustomerComplaintDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [decision, setDecision] = useState<"cancel" | "reopen">();
  const [deciding, setDeciding] = useState(false);

  const { canView, canCreate, canEdit, canApprove } = usePermission();
  const canCreate8D = canEdit("customer_quality") && canCreate("capa");

  const load = useCallback(async () => {
    if (!id) return;
    setLoading(true);
    try {
      setData(await getComplaint(id));
    } catch {
      message.error(t("messages.loadComplaintFailed", "客诉加载失败"));
    } finally {
      setLoading(false);
    }
  }, [id, message, t]);

  useEffect(() => { void load(); }, [load]);

  useEffect(() => {
    if (!data) return;
    form.setFieldsValue({
      ...data,
      occurred_date: data.occurred_date ? dayjs(data.occurred_date) : null,
      received_date: data.received_date ? dayjs(data.received_date) : null,
      due_date: data.due_date ? dayjs(data.due_date) : null,
    });
    linkForm.setFieldsValue({ capa_ref_id: data.capa_ref_id, fmea_ref_id: data.fmea_ref_id });
  }, [data, form, linkForm]);

  const save = async (values: Record<string, unknown>) => {
    if (!id) return;
    try {
      await updateComplaint(id, {
        ...values,
        occurred_date: values.occurred_date ? (values.occurred_date as dayjs.Dayjs).format("YYYY-MM-DD") : null,
        received_date: values.received_date ? (values.received_date as dayjs.Dayjs).format("YYYY-MM-DD") : undefined,
        due_date: values.due_date ? (values.due_date as dayjs.Dayjs).format("YYYY-MM-DD") : null,
      });
      await load();
      message.success(tc("messages.saveSuccess", "已保存"));
    } catch {
      message.error(tc("messages.saveFailed", "保存失败"));
    }
  };

  const runAction = async (action: () => Promise<CustomerComplaint>, success: string) => {
    try {
      await action();
      message.success(success);
      await load();
    } catch (failure) {
      const detail: unknown = (failure as { response?: { data?: { detail?: unknown } } }).response?.data?.detail;
      message.error(typeof detail === "string" ? detail : tc("messages.operationFailed", "操作失败"));
    }
  };

  const handleLinks = async (values: { capa_ref_id?: string; fmea_ref_id?: string; capa_document_no?: string }) => {
    if (!id) return;
    try {
      if (canView("capa") && values.capa_ref_id) await linkComplaintCAPA(id, values.capa_ref_id);
      if (canView("fmea") && values.fmea_ref_id) await linkComplaintFMEA(id, values.fmea_ref_id);
      if (canCreate8D && values.capa_document_no) await createCAPAFromComplaint(id, values.capa_document_no);
      message.success(t("messages.linksUpdated", "关联已更新"));
      await load();
    } catch {
      message.error(t("messages.linksUpdateFailed", "关联失败"));
    }
  };

  async function submitDecision(values: ComplaintWithdrawal & { new_serial_numbers: string[] }) {
    if (!data || !decision || deciding) return;
    setDeciding(true);
    try {
      if (decision === "reopen") await reopenComplaint(data.complaint_id, values);
      else await cancelComplaint(data.complaint_id, values);
      setDecision(undefined);
      await load();
      message.success(tc("messages.saveSuccess"));
    } catch (failure) {
      const detail: unknown = (failure as { response?: { data?: { detail?: unknown } } }).response?.data?.detail;
      message.error(typeof detail === "string" ? detail : tc("messages.operationFailed"));
    } finally {
      setDeciding(false);
    }
  }

  return (
    <PageShell
      title={
        <Space wrap>
          <Button onClick={() => navigate("/customer-quality")}>{tc("actions.back", "返回")}</Button>
          <span>{data?.complaint_no || t("page.complaintDetailTitle", "客诉详情")}</span>
          {data && <StatusBadge status={severityVariant(data.severity)}>{data.severity}</StatusBadge>}
          {data && <StatusBadge status={complaintStatusVariant(data.status)}>{t(`status.complaint.${data.status}`, data.status)}</StatusBadge>}
          {data?.supplier_id && <SupplierBadge supplierId={data.supplier_id} />}
          {data?.fmea_ref_id && <RelatedFMEALink fmeaRefId={data.fmea_ref_id} />}
        </Space>
      }
      actions={
        data?.status === "closed" ? (
          <Space wrap>
            {canApprove("customer_quality") && <Button onClick={() => setDecision("reopen")}>{t("evidence.reopenComplaint")}</Button>}
            <CloseoutDownloadButton collection="customer-complaints" id={data.complaint_id} number={data.complaint_no} />
          </Space>
        ) : canEdit('customer_quality') && data ? (
          <Space wrap>
            <Button onClick={() => runAction(() => startComplaintInvestigation(data.complaint_id), t("messages.investigationStarted", "已进入调查"))}>{t("actions.investigate", "调查")}</Button>
            {canApprove('customer_quality') && data.status === "investigating" && <Button
              onClick={() => runAction(() => markComplaintResponded(data.complaint_id), t("messages.markedResponded", "已标记回复"))}>{t("actions.markResponded", "已回复")}</Button>}
            {canApprove("customer_quality") && ["open", "investigating"].includes(data.status) &&
              <Button onClick={() => setDecision("cancel")}>{tc("actions.cancel", "取消")}</Button>}
          </Space>
        ) : null
      }
    >
      {data && <ComplaintEvidencePanel complaint={data} canEdit={canEdit('customer_quality')}
        canApprove={canApprove('customer_quality')} reload={load} />}
      {data && <ComplaintImpactPanel complaint={data} canApprove={canApprove("customer_quality")} reload={load} />}
      {data && <ComplaintSchedulePanel complaint={data} canApprove={canApprove("customer_quality")} reload={load} />}
      {data && (data.prior_complaint_id || data.reopenings.length > 0) && (
        <DataCard title={t("evidence.complaintHistory")}>
          {data.prior_complaint_id && <Button onClick={() => navigate(`/customer-quality/complaints/${data.prior_complaint_id}`)}>
            {t("evidence.priorComplaint")}
          </Button>}
          {data.reopenings.map((row) => <p key={row.customer_evidence_ref}>
            {row.customer_evidence_ref} · {row.new_serial_numbers.join("、")} · {row.reason}
          </p>)}
          {data.previous_closures.map((row) => <p key={row.closed_at}>{t("evidence.previousClosure")} · {new Date(row.closed_at).toLocaleString()}</p>)}
        </DataCard>
      )}
      <div className="customer-quality-record">
        <DataCard title={t("form.complaint.complaintNo", "投诉信息")}>
          <Spin spinning={loading}>
            <Form form={form} layout="vertical" onFinish={save} disabled={!canEdit('customer_quality')}>
              <div className="customer-quality-fields">
                <Form.Item name="category" label={t("form.complaint.category", "分类")}><Select options={[
                  { value: "safety", label: t("category.safety", "安全") },
                  { value: "function", label: t("category.function", "功能") },
                  { value: "appearance", label: t("category.appearance", "外观") },
                  { value: "delivery", label: t("category.delivery", "交付") },
                ]} /></Form.Item>
                <Form.Item name="severity" label={t("form.complaint.severity", "严重等级")}><Select options={[
                  { value: "致命", label: t("severity.fatal", "致命") },
                  { value: "严重", label: t("severity.serious", "严重") },
                  { value: "一般", label: t("severity.general", "一般") },
                  { value: "轻微", label: t("severity.minor", "轻微") },
                ]} /></Form.Item>
                <Form.Item name="impact_qty" label={t("form.complaint.impactQty", "影响数量")}><InputNumber style={{ width: "100%" }} min={0} /></Form.Item>
                <Form.Item name="product_id" label={t("form.complaint.productId", "产品号")}><Input /></Form.Item>
                <Form.Item name="batch_no" label={t("form.complaint.batchNo", "批次号")}><Input /></Form.Item>
                <Form.Item name="serial_number" label={t("form.complaint.serialNumber", "序列号")}><Input /></Form.Item>
                <Form.Item name="occurred_date" label={t("form.complaint.occurredDate", "发生日期")}><DatePicker style={{ width: "100%" }} /></Form.Item>
                <Form.Item name="received_date" label={t("form.complaint.receivedDate", "接收日期")}><DatePicker style={{ width: "100%" }} /></Form.Item>
                <Form.Item name="due_date" label={t("form.complaint.dueDate", "期限")}><DatePicker style={{ width: "100%" }} /></Form.Item>
              </div>
              <Form.Item name="defect_desc" label={t("form.complaint.defectDesc", "投诉描述")}><Input.TextArea rows={3} /></Form.Item>
              <Form.Item name="preliminary_response" label={t("form.complaint.preliminaryResponse", "初步回复")}><Input.TextArea rows={3} /></Form.Item>
              <Form.Item name="root_cause" label={t("form.complaint.rootCause", "根因")}><Input.TextArea rows={3} /></Form.Item>
              <Form.Item name="corrective_action" label={t("form.complaint.correctiveAction", "纠正措施")}><Input.TextArea rows={3} /></Form.Item>
              <Form.Item name="supplier_responsibility" label={t("form.complaint.supplierResponsibility", "供应商责任")} valuePropName="checked"><Switch /></Form.Item>
              {canEdit('customer_quality') && <Button type="primary" htmlType="submit">{tc("actions.save", "保存")}</Button>}
            </Form>
          </Spin>
        </DataCard>

        <DataCard title={t("sections.linksAndEvidence", "关联与证据")}>
          <Form form={linkForm} layout="vertical" onFinish={handleLinks} disabled={!canEdit('customer_quality')}>
            {canView("capa") && (
              <Form.Item preserve={false} name="capa_ref_id" label={t("form.links.capaRefId", "关联 CAPA ID")}><Input /></Form.Item>
            )}
            {canView("fmea") && (
              <Form.Item preserve={false} name="fmea_ref_id" label={t("form.links.fmeaRefId", "关联 FMEA ID")}><Input /></Form.Item>
            )}
            {canCreate8D && (
              <Form.Item name="capa_document_no" preserve={false} label={t("form.links.eightDNo", "新建 8D 编号")}>
                <Input placeholder={t("form.links.eightDPlaceholder", "如 8D-2026-010")} />
              </Form.Item>
            )}
            {canEdit("customer_quality") && (canView("capa") || canView("fmea")) && (
              <Button type="primary" htmlType="submit">{t("actions.updateLinks", "更新关联")}</Button>
            )}
          </Form>
          <pre style={{ marginTop: 16, whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>
            {JSON.stringify(data?.attachments || [], null, 2)}
          </pre>
        </DataCard>
      </div>
      <Modal open={!!decision} title={decision === "reopen" ? t("evidence.reopenComplaint") : t("evidence.cancelComplaint")}
        onOk={() => decisionForm.submit()} onCancel={() => setDecision(undefined)} confirmLoading={deciding} destroyOnHidden>
        <Form form={decisionForm} preserve={false} layout="vertical" onFinish={submitDecision}>
          <Form.Item name="reason" label={t("evidence.evidenceReason")} rules={[{ required: true, whitespace: true }]}>
            <Input.TextArea maxLength={2000} />
          </Form.Item>
          <Form.Item name="customer_evidence_ref" label={t("evidence.customerEvidenceReference")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={200} />
          </Form.Item>
          {decision === "reopen" && <Form.Item name="new_serial_numbers" label={t("evidence.newReportedSerials")}
            rules={[{ required: true, type: "array", min: 1 }]}>
            <Select mode="tags" tokenSeparators={[",", "，"]} />
          </Form.Item>}
        </Form>
      </Modal>
    </PageShell>
  );
}
