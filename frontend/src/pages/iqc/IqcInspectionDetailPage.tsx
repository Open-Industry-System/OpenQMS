import { useState, useEffect, useCallback, useMemo } from "react";
import {
  Button,
  Tag,
  Space,
  Form,
  Input,
  Select,
  App,
  Alert,
  Checkbox,
  Table,
  Row,
  Col,
  Steps,
  InputNumber,
  Modal,
  Descriptions,
  Divider,
  Spin,
} from "antd";
import {
  ArrowLeftOutlined,
  PlayCircleOutlined,
  CheckCircleOutlined,
  DownloadOutlined,
} from "@ant-design/icons";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { usePermission } from "../../hooks/usePermission";
import type { IqcInspectionDetail, IqcInspectionItem, IqcReinspectionRequest } from "../../types";
import {
  getInspection,
  downloadInspectionReport,
  startInspection,
  judgeInspection,
  closeInspection,
  triggerScar,
  triggerIqcCapa,
  requestReinspect,
  updateInspection,
} from "../../api/iqc";
import { PageShell, DataCard } from "../../components/design";
import IqcInventoryPanel from "./IqcInventoryPanel";
import IqcHistoryDrawer from "./IqcHistoryDrawer";
import IqcInvestigationDrawer from "./IqcInvestigationDrawer";
import IqcMeasurementPanel, { IqcRecordedSamples } from "./IqcMeasurementPanel";

const { Option } = Select;
const { TextArea } = Input;

function statusToStep(status: string): number {
  switch (status) {
    case "pending":
      return 0;
    case "inspecting":
      return 1;
    case "judged":
      return 2;
    case "closed":
      return 3;
    default:
      return 0;
  }
}

export default function IqcInspectionDetailPage() {
  const { t } = useTranslation("iqc");
  const { t: tc } = useTranslation("common");
  const { message } = App.useApp();
  const { id } = useParams<{ id: string }>();
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const { canCreate, canEdit, canApprove } = usePermission();

  const [inspection, setInspection] = useState<IqcInspectionDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [historyOpen, setHistoryOpen] = useState(() => searchParams.get("history") === "1");
  const [judgeForm] = Form.useForm();
  const [reinspectionForm] = Form.useForm<Omit<IqcReinspectionRequest, "source_lot_no">>();
  const [receiptForm] = Form.useForm<{ lot_no?: string; part_revision?: string; supplier_site?: string; receipt_verification_evidence: string; reason: string }>();
  const [capaForm] = Form.useForm<{ reason: string }>();
  const [activeAction, setActiveAction] = useState<"reinspection" | "receipt" | "capa" | null>(null);
  const [savingAction, setSavingAction] = useState(false);
  const judgment = Form.useWatch("inspection_result", judgeForm);

  const statusMap = useMemo<Record<string, { label: string; color: string }>>(
    () => ({
      pending: { label: t("status.inspection.pending"), color: "orange" },
      inspecting: { label: t("status.inspection.inspecting"), color: "blue" },
      judged: { label: t("status.inspection.judged"), color: "cyan" },
      closed: { label: t("status.inspection.closed"), color: "default" },
    }),
    [t]
  );

  const resultMap = useMemo<Record<string, { label: string; color: string }>>(
    () => ({
      pending: { label: t("status.result.pending"), color: "default" },
      accepted: { label: t("status.result.accepted"), color: "green" },
      rejected: { label: t("status.result.rejected"), color: "red" },
      concession: { label: t("status.result.concession"), color: "gold" },
    }),
    [t]
  );

  const fetchInspection = useCallback(async () => {
    if (!id) return;
    setLoading(true);
    try {
      const data = await getInspection(id);
      setInspection(data);
    } catch {
      message.error(t("messages.loadInspectionFailed"));
    } finally {
      setLoading(false);
    }
  }, [id, message, t]);

  useEffect(() => {
    fetchInspection();
  }, [fetchInspection]);

  const handleDownloadReport = async () => {
    if (!inspection) return;
    setDownloading(true);
    try {
      await downloadInspectionReport(inspection.inspection_id, inspection.inspection_no);
    } catch {
      message.error(t("messages.downloadInspectionReportFailed"));
    } finally {
      setDownloading(false);
    }
  };

  const handleStart = async () => {
    if (!id) return;
    try {
      await startInspection(id);
      message.success(t("messages.inspectionStarted"));
      fetchInspection();
    } catch (e: unknown) {
      const err = e as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || tc("messages.operationFailed"));
    }
  };

  const handleJudge = async (values: Record<string, unknown>) => {
    if (!id) return;
    try {
      await judgeInspection(id, {
        inspection_result: values.inspection_result as string,
        defect_qty: (values.defect_qty as number) || 0,
        defect_description: (values.defect_description as string) || null,
        sample_qty: (values.sample_qty as number) || null,
        part_revision: (values.part_revision as string | undefined)?.trim() || undefined,
        has_safety_defect: values.inspection_result === "rejected" && Boolean(values.has_safety_defect),
        confirmed_repeat: values.inspection_result === "rejected" && Boolean(values.confirmed_repeat),
      });
      message.success(t("messages.judgementSubmitted"));
      fetchInspection();
    } catch (e: unknown) {
      const err = e as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || tc("messages.operationFailed"));
    }
  };

  const handleClose = async () => {
    if (!id) return;
    try {
      await closeInspection(id);
      message.success(t("messages.inspectionClosed"));
      fetchInspection();
    } catch (e: unknown) {
      const err = e as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || tc("messages.operationFailed"));
    }
  };

  const handleTriggerScar = async () => {
    if (!id) return;
    try {
      const result = await triggerScar(id);
      message.success(t("messages.scarTriggered"));
      if (result.linked_scar_id) {
        navigate(`/scars/${result.linked_scar_id}`);
      } else {
        fetchInspection();
      }
    } catch (e: unknown) {
      const err = e as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || tc("messages.operationFailed"));
    }
  };

  const saveAction = async () => {
    if (!id || !inspection || !activeAction) return;
    setSavingAction(true);
    try {
      if (activeAction === "reinspection" && inspection.lot_no) {
        const values = await reinspectionForm.validateFields();
        const child = await requestReinspect(id, { ...values, source_lot_no: inspection.lot_no });
        message.success(t("messages.reinspectRequested"));
        navigate(`/iqc/inspections/${child.inspection_id}`);
      } else if (activeAction === "receipt") {
        await updateInspection(id, await receiptForm.validateFields());
        await fetchInspection();
      } else if (activeAction === "capa" && inspection.lot_no) {
        const { reason } = await capaForm.validateFields();
        const result = await triggerIqcCapa(id, { reason, lot_no: inspection.lot_no });
        if (result.linked_capa_id) navigate(`/capa/${result.linked_capa_id}`);
      }
      setActiveAction(null);
    } catch (e: unknown) {
      const err = e as { errorFields?: unknown[]; response?: { data?: { detail?: string } } };
      if (!err.errorFields) message.error(err.response?.data?.detail || tc("messages.operationFailed"));
    } finally {
      setSavingAction(false);
    }
  };

  const itemColumns = useMemo(
    () => [
      { title: t("table.sortOrder"), dataIndex: "sort_order", width: 60 },
      { title: t("table.category"), dataIndex: "category", width: 100 },
      { title: t("table.itemName"), dataIndex: "item_name", width: 200 },
      { title: t("table.inspectType"), dataIndex: "inspect_type", width: 100 },
      { title: t("table.specUpper"), dataIndex: "spec_upper", width: 100, render: (v: number | null) => v ?? "—" },
      { title: t("table.specLower"), dataIndex: "spec_lower", width: 100, render: (v: number | null) => v ?? "—" },
      { title: t("table.sampleSize"), dataIndex: "sample_size", width: 80, render: (v: number | null) => v ?? "—" },
      { title: t("table.acceptNo"), dataIndex: "accept_no", width: 60, render: (v: number | null) => v ?? "—" },
      { title: t("table.rejectNo"), dataIndex: "reject_no", width: 60, render: (v: number | null) => v ?? "—" },
      { title: t("table.defectQty"), dataIndex: "defect_qty", width: 80 },
      {
        title: t("table.result"),
        dataIndex: "result",
        width: 100,
        render: (result: string) => {
          const cfg = resultMap[result] || { label: result, color: "default" };
          return <Tag color={cfg.color}>{cfg.label}</Tag>;
        },
      },
      { title: t("table.remark"), dataIndex: "remark", ellipsis: true, render: (v: string | null) => v || "—" },
    ],
    [t, resultMap]
  );

  if (!inspection) {
    return <div>{tc("messages.loading")}</div>;
  }

  return (
    <PageShell
      title={t("detail.inspectionInfo")}
      actions={
        <Space wrap>
          <Button icon={<ArrowLeftOutlined />} onClick={() => navigate("/iqc/inspections")}>
            {t("actions.backToList")}
          </Button>
          <Button onClick={() => setHistoryOpen(true)}>{t("history.title")}</Button>
          {id === inspection.inspection_id && inspection.investigation_available && (
            <IqcInvestigationDrawer id={id} allowHandoff={canEdit("iqc") && canCreate("capa")} />
          )}
          {inspection.status === "pending" && canEdit('iqc') && (
            <Button type="primary" icon={<PlayCircleOutlined />} onClick={handleStart}
              disabled={inspection.receipt_source?.verification_status === "pending_verification"}>
              {t("actions.startInspection")}
            </Button>
          )}
          {["judged", "closed", "completed"].includes(inspection.status) && (
            <Button icon={<DownloadOutlined />} loading={downloading} onClick={handleDownloadReport}>
              {t("actions.downloadInspectionReport")}
            </Button>
          )}
          {inspection.status === "judged" && !inspection.release_review_required && canApprove('iqc') && (
            <Button type="primary" onClick={handleClose}>
              {t("actions.closeInspection")}
            </Button>
          )}
          {inspection.status === "judged" && inspection.inspection_result === "rejected" && canEdit('iqc') && (
            <>
              {canCreate("scar") && (!inspection.release_review_required || inspection.linked_scar_id) && <Button danger onClick={handleTriggerScar}>
                {t("actions.triggerScar")}
              </Button>}
              {!inspection.release_review_required && inspection.lot_no && <Button onClick={() => {
                reinspectionForm.resetFields();
                setActiveAction("reinspection");
              }}>{t("actions.requestReinspect")}</Button>}
              {canCreate("capa") && !inspection.release_review_required && inspection.lot_no
                && (inspection.has_safety_defect || inspection.previous_exception_id) && (
                  <Button onClick={() => {
                    if (inspection.linked_capa_id) {
                      navigate(`/capa/${inspection.linked_capa_id}`);
                      return;
                    }
                    capaForm.resetFields();
                    setActiveAction("capa");
                  }}>{t("intake.capa")}</Button>
                )}
            </>
          )}
        </Space>
      }
    >
      <DataCard title={t("detail.inspectionInfo")}>
        <Spin spinning={loading}>
          <Steps current={statusToStep(inspection.status)} style={{ marginBottom: 24 }}>
            <Steps.Step title={t("steps.pending")} />
            <Steps.Step title={t("steps.inspecting")} />
            <Steps.Step title={t("steps.judged")} />
            <Steps.Step title={t("steps.closed")} />
          </Steps>

          <Descriptions bordered column={{ xs: 1, sm: 1, md: 1, lg: 3, xl: 3, xxl: 3 }}>
            <Descriptions.Item label={t("table.inspectionNo")}>{inspection.inspection_no}</Descriptions.Item>
            <Descriptions.Item label={t("table.partNo")}>{inspection.part_no || "—"}</Descriptions.Item>
            <Descriptions.Item label={t("table.partName")}>{inspection.part_name || "—"}</Descriptions.Item>
            <Descriptions.Item label={t("concession.partRevision")}>{inspection.part_revision || "—"}</Descriptions.Item>
            <Descriptions.Item label={t("table.lotNo")}>{inspection.lot_no || "—"}</Descriptions.Item>
            <Descriptions.Item label={t("table.lotQty")}>{inspection.lot_qty || "—"}</Descriptions.Item>
            <Descriptions.Item label={t("table.sampleSize")}>{inspection.sample_qty || "—"}</Descriptions.Item>
            <Descriptions.Item label={t("table.inspectionMode")}>
              {inspection.inspection_mode === "quick" ? t("inspectionMode.quick") : t("inspectionMode.detailed")}
            </Descriptions.Item>
            <Descriptions.Item label={t("table.status")}>
              <Tag color={statusMap[inspection.status]?.color}>
                {statusMap[inspection.status]?.label}
              </Tag>
            </Descriptions.Item>
            <Descriptions.Item label={t("table.inspectionResult")}>
              <Tag color={resultMap[inspection.inspection_result]?.color}>
                {resultMap[inspection.inspection_result]?.label}
              </Tag>
            </Descriptions.Item>
            <Descriptions.Item label={t("descriptions.aqlLevel")}>{inspection.aql_level || "—"}</Descriptions.Item>
            <Descriptions.Item label={t("descriptions.inspectionLevel")}>{inspection.inspection_level || "—"}</Descriptions.Item>
            <Descriptions.Item label={t("descriptions.codeLetter")}>{inspection.sampling_plan?.resolved_code_letter || inspection.code_letter || "—"}</Descriptions.Item>
            <Descriptions.Item label={t("descriptions.acceptNo")}>{inspection.accept_number ?? "—"}</Descriptions.Item>
            <Descriptions.Item label={t("descriptions.rejectNo")}>{inspection.reject_number ?? "—"}</Descriptions.Item>
            <Descriptions.Item label={t("table.defectQty")}>{inspection.defect_qty}</Descriptions.Item>
            <Descriptions.Item label={t("table.inspectionDate")}>{inspection.inspection_date || "—"}</Descriptions.Item>
            {inspection.inspection_plan && <Descriptions.Item label={t("intake.approvedPlan")}>
              {inspection.inspection_plan.approved_reference}
            </Descriptions.Item>}
            {inspection.sampling_plan && <Descriptions.Item label={t("intake.samplingTable")}>
              {inspection.sampling_plan.sampling_standard} {inspection.sampling_plan.table}
              {inspection.sampling_plan.full_inspection && ` · ${t("intake.fullInspection")}`}
            </Descriptions.Item>}
          </Descriptions>
        </Spin>
      </DataCard>

      {inspection.receipt_source && <DataCard title={t("intake.receiptSource")} extra={
        inspection.status === "pending" && canEdit("iqc") && <Button onClick={() => {
          receiptForm.resetFields();
          receiptForm.setFieldsValue({
            lot_no: inspection.lot_no ?? undefined, part_revision: inspection.part_revision ?? undefined,
            supplier_site: inspection.receipt_source?.supplier_site ?? undefined,
          });
          setActiveAction("receipt");
        }}>{t("intake.verifyReceipt")}</Button>
      }>
        {inspection.receipt_source.verification_status === "pending_verification" && <Alert
          type="warning" showIcon message={t("intake.verificationPending")}
          description={inspection.receipt_source.verification_issues.join("，")}
        />}
        <Descriptions column={{ xs: 1, sm: 1, md: 1, lg: 2, xl: 2, xxl: 2 }}>
          <Descriptions.Item label={t("intake.purchase")}>
            {inspection.receipt_source.purchase_order_no} / {inspection.receipt_source.purchase_order_line}
          </Descriptions.Item>
          <Descriptions.Item label={t("intake.receiptNo")}>
            {inspection.receipt_source.receipt_no} / {inspection.receipt_source.receipt_line}
          </Descriptions.Item>
          <Descriptions.Item label={t("intake.manufacturingSite")}>
            {inspection.receipt_source.supplier_site || "—"}
          </Descriptions.Item>
        </Descriptions>
      </DataCard>}

      {inspection.containment && <IqcInventoryPanel inspection={inspection} reload={fetchInspection} />}
      {historyOpen && <IqcHistoryDrawer key={inspection.inspection_id} inspection={inspection} reload={fetchInspection}
        onClose={() => setHistoryOpen(false)} />}

      <Divider />

      {inspection.status === "inspecting" && canEdit('iqc') && !!inspection.items.length && (
        <IqcMeasurementPanel inspection={inspection} reload={fetchInspection} />
      )}

      {inspection.status === "inspecting" && canApprove('iqc') && (
        <DataCard title={t("detail.judgement")} style={{ marginTop: 16 }}>
          <Form form={judgeForm} onFinish={handleJudge} layout="vertical">
            <Row gutter={16}>
              <Col xs={24} lg={8}>
                <Form.Item
                  name="inspection_result"
                  label={t("form.inspectionResult")}
                  rules={[{ required: true }]}
                >
                  <Select placeholder={t("placeholder.selectResult")}>
                    <Option value="accepted">{t("status.result.accepted")}</Option>
                    <Option value="rejected">{t("status.result.rejected")}</Option>
                  </Select>
                </Form.Item>
              </Col>
              <Col xs={24} lg={8}>
                <Form.Item name="defect_qty" label={t("form.defectQty")} initialValue={0}>
                  <InputNumber min={0} style={{ width: "100%" }} />
                </Form.Item>
              </Col>
              <Col xs={24} lg={8}>
                <Form.Item name="sample_qty" label={t("form.sampleQty")}>
                  <InputNumber min={0} style={{ width: "100%" }} />
                </Form.Item>
              </Col>
            </Row>
            {!inspection.part_revision && <Form.Item name="part_revision" label={t("concession.partRevision")}>
              <Input maxLength={50} />
            </Form.Item>}
            <Form.Item name="defect_description" label={t("form.defectDescription")}>
              <TextArea rows={3} />
            </Form.Item>
            {judgment === "rejected" && <Space>
              <Form.Item name="has_safety_defect" valuePropName="checked">
                <Checkbox>{t("intake.safetyDefect")}</Checkbox>
              </Form.Item>
              <Form.Item name="confirmed_repeat" valuePropName="checked">
                <Checkbox>{t("intake.confirmedRepeat")}</Checkbox>
              </Form.Item>
            </Space>}
            <Button type="primary" htmlType="submit" icon={<CheckCircleOutlined />}>
              {t("form.submitJudgement")}
            </Button>
          </Form>
        </DataCard>
      )}

      <Divider />

      <DataCard title={t("detail.inspectionItems")}>
        <Table<IqcInspectionItem>
          className="qf-table"
          rowKey="item_id"
          columns={itemColumns}
          dataSource={inspection.items || []}
          scroll={{ x: 1200 }}
          pagination={false}
          expandable={{ rowExpandable: item => !!item.measurements.length,
            expandedRowRender: item => <IqcRecordedSamples item={item} /> }}
        />
      </DataCard>
      {activeAction && <Modal
        title={t(activeAction === "reinspection" ? "actions.requestReinspect" : activeAction === "receipt" ? "intake.verifyReceipt" : "intake.capa")}
        open onCancel={() => setActiveAction(null)} onOk={saveAction} confirmLoading={savingAction} forceRender
      >
        {activeAction === "reinspection" && <Form form={reinspectionForm} layout="vertical" initialValues={{ scrapped_quantity: 0 }}>
          <Form.Item name="lot_no" label={t("intake.sortedLot")} rules={[{ required: true, whitespace: true }]}><Input maxLength={100} /></Form.Item>
          <Form.Item name="quantity" label={t("intake.sortedQuantity")} rules={[{ required: true }]}><InputNumber min={1} precision={0} max={inspection.lot_qty ?? undefined} /></Form.Item>
          <Form.Item name="scrapped_quantity" label={t("intake.scrappedQuantity")} rules={[{ required: true }]}><InputNumber min={0} precision={0} /></Form.Item>
          <Form.Item name="evidence_reference" label={t("intake.sourceEvidence")} rules={[{ required: true, whitespace: true }]}><Input maxLength={100} /></Form.Item>
          <Form.Item name="reason" label={t("intake.reason")} rules={[{ required: true, whitespace: true }]}><TextArea maxLength={1000} /></Form.Item>
        </Form>}
        {activeAction === "receipt" && <Form form={receiptForm} layout="vertical">
          <Form.Item name="lot_no" label={t("table.lotNo")}><Input maxLength={100} /></Form.Item>
          <Form.Item name="part_revision" label={t("concession.partRevision")}><Input maxLength={50} /></Form.Item>
          <Form.Item name="supplier_site" label={t("intake.manufacturingSite")}><Input maxLength={100} /></Form.Item>
          <Form.Item name="receipt_verification_evidence" label={t("intake.sourceEvidence")} rules={[{ required: true, whitespace: true }]}><Input maxLength={100} /></Form.Item>
          <Form.Item name="reason" label={t("intake.reason")} rules={[{ required: true, whitespace: true }]}><TextArea maxLength={1000} /></Form.Item>
        </Form>}
        {activeAction === "capa" && <Form form={capaForm} layout="vertical">
          <Form.Item name="reason" label={t("intake.reason")} rules={[{ required: true, whitespace: true }]}><TextArea maxLength={1000} /></Form.Item>
        </Form>}
      </Modal>}
    </PageShell>
  );
}
