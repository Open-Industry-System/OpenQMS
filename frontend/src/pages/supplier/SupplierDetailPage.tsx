import { useState, useEffect, useCallback } from "react";
import {
  Card,
  Button,
  Tag,
  Space,
  Form,
  Input,
  Select,
  DatePicker,
  App,
  Tabs,
  Table,
  List,
  Modal,
  Popconfirm,
  Row,
  Col,
  Steps,
  Slider,
  Spin,
  InputNumber,
  Typography,
} from "antd";
import {
  ArrowLeftOutlined,
  PlusOutlined,
  DeleteOutlined,
  EditOutlined,
} from "@ant-design/icons";
import { useNavigate, useParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { useAuthStore } from "../../store/authStore";
import { usePermission } from "../../hooks/usePermission";
import type { Supplier, SupplierCertification, SupplierEvaluation, AuditPlan } from "../../types";
import client from "../../api/client";
import {
  getSupplier,
  createSupplier,
  updateSupplier,
  listCertifications,
  createCertification,
  updateCertification,
  deleteCertification,
  listEvaluations,
  createEvaluation,
  decideSupplierEvaluation,
  rejectSupplier,
} from "../../api/supplier";
import { listAuditPlans } from "../../api/audit";
import PageShell from "../../components/design/PageShell";
import DataCard from "../../components/design/DataCard";
import StatusBadge from "../../components/design/StatusBadge";
import SupplierDecisionModal, { type SupplierDecision } from "./components/SupplierDecisionModal";
import dayjs from "dayjs";
import { GRADE_COLORS } from "./gradeColors";

const { Option } = Select;
const { TextArea } = Input;
const { Text } = Typography;

function useStatusMap(): Record<string, { label: string; color: string }> {
  const { t } = useTranslation("supplier");
  return {
    pending_review: { label: t("status.pending_review"), color: "default" },
    audit_required: { label: t("status.audit_required"), color: "processing" },
    approved: { label: t("status.approved"), color: "success" },
    rejected: { label: t("status.rejected"), color: "error" },
    suspended: { label: t("status.suspended"), color: "warning" },
  };
}

function statusToStep(status: string): number {
  switch (status) {
    case "pending_review":
      return 0;
    case "audit_required":
      return 1;
    case "approved":
      return 2;
    case "rejected":
      return 2;
    case "suspended":
      return 2;
    default:
      return 0;
  }
}

function calcBaseScore(
  q: number,
  d: number,
  s: number,
): number {
  return Math.round((q * 0.35 + d * 0.3 + s * 0.15) * 10) / 10;
}

export default function SupplierDetailPage() {
  const { message } = App.useApp();
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const { user } = useAuthStore();
  const { t } = useTranslation("supplier");
  const { t: tc } = useTranslation("common");
  const STATUS_MAP = useStatusMap();

  const { canEdit, canApprove, canView } = usePermission();
  const canViewAudits = canView("audit");

  const [supplier, setSupplier] = useState<Supplier | null>(null);
  const isNew = id === "new";
  const [loading, setLoading] = useState(!isNew);
  const [editing, setEditing] = useState(isNew);
  const [saving, setSaving] = useState(false);
  const [infoForm] = Form.useForm();

  const [certs, setCerts] = useState<SupplierCertification[]>([]);
  const [certsLoading, setCertsLoading] = useState(false);
  const [certModalOpen, setCertModalOpen] = useState(false);
  const [certEditing, setCertEditing] = useState<SupplierCertification | null>(null);
  const [certForm] = Form.useForm();
  const [certSaving, setCertSaving] = useState(false);

  const [evals, setEvals] = useState<SupplierEvaluation[]>([]);
  const [evalsLoading, setEvalsLoading] = useState(false);
  const [evalForm] = Form.useForm();
  const [evalSaving, setEvalSaving] = useState(false);
  const [evalPreview, setEvalPreview] = useState<number | null>(null);
  const [evaluationToReturn, setEvaluationToReturn] = useState<SupplierEvaluation>();
  const [evaluationReturnReason, setEvaluationReturnReason] = useState("");

  const [plans, setAuditPlans] = useState<AuditPlan[]>([]);
  const auditPlans = canViewAudits && supplier?.product_scope
    ? plans.filter(plan => plan.audit_category === "supplier" && plan.factory_id === supplier.factory_id
      && plan.product_line_code === supplier.product_scope)
    : [];

  const [rejectModalVisible, setRejectModalVisible] = useState(false);
  const [rejectReason, setRejectReason] = useState("");
  const [decision, setDecision] = useState<SupplierDecision>();
  const [transitioning, setTransitioning] = useState(false);

  const [relatedData, setRelatedData] = useState<{
    complaints: Array<{ id: string; no: string; status: string }>;
    iqc_rejects: Array<{ id: string; no: string; result: string }>;
    scars: Array<{ id: string; no: string; status: string }>;
  }>({ complaints: [], iqc_rejects: [], scars: [] });

  const loadSupplier = useCallback(async () => {
    if (!id || id === "new") return;
    setLoading(true);
    try {
      const s = await getSupplier(id);
      setSupplier(s);
    } catch {
      message.error(t("messages.loadSupplierFailed"));
    } finally {
      setLoading(false);
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);

  const loadCerts = useCallback(async () => {
    if (!id || id === "new") return;
    setCertsLoading(true);
    try {
      const data = await listCertifications(id);
      setCerts(data);
    } catch {
      message.error(t("messages.loadCertificatesFailed"));
    } finally {
      setCertsLoading(false);
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);

  const loadEvals = useCallback(async () => {
    if (!id || id === "new") return;
    setEvalsLoading(true);
    try {
      const data = await listEvaluations(id);
      setEvals(data);
    } catch {
      message.error(t("messages.loadEvaluationsFailed"));
    } finally {
      setEvalsLoading(false);
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);

  const loadAuditPlans = useCallback(async () => {
    setAuditPlans([]);
    if (!canViewAudits) return;
    try {
      const resp = await listAuditPlans({ page_size: 200, audit_category: "supplier" });
      setAuditPlans(resp.items);
    } catch {
      // The supplier can still be edited without an audit link.
    }
  }, [canViewAudits]);

  const loadRelated = useCallback(async () => {
    if (!id || id === "new") return;
    try {
      const resp = await client.get(`/suppliers/${id}/related`);
      setRelatedData(resp.data);
    } catch {
      // non-critical
    }
  }, [id]);

  useEffect(() => {
    Promise.all([loadSupplier(), loadCerts(), loadEvals(), loadAuditPlans(), loadRelated()]);
  }, [loadSupplier, loadCerts, loadEvals, loadAuditPlans, loadRelated]);

  // Populate info form when supplier loads or editing starts
  useEffect(() => {
    if (supplier && editing) {
      infoForm.setFieldsValue({
        name: supplier.name,
        short_name: supplier.short_name,
        contact_name: supplier.contact_name,
        contact_phone: supplier.contact_phone,
        contact_email: supplier.contact_email,
        address: supplier.address,
        manufacturing_site: supplier.manufacturing_site,
        product_scope: supplier.product_scope,
        audit_plan_id: canViewAudits ? supplier.audit_plan_id : undefined,
      });
    }
  }, [supplier, editing, infoForm, canViewAudits]);

  const handleSaveInfo = async () => {
    if (!id && !isNew) return;
    try {
      const values = await infoForm.validateFields();
      setSaving(true);
      if (isNew) {
        const created = await createSupplier(values);
        message.success(t("messages.createSuccess"));
        navigate(`/suppliers/${created.supplier_id}`, { replace: true });
      } else {
        if (values.audit_plan_id === supplier?.audit_plan_id) delete values.audit_plan_id;
        const updated = await updateSupplier(id!, values);
        setSupplier(updated);
        setEditing(false);
        message.success(t("messages.saveSuccess"));
      }
    } catch (err: unknown) {
      if (err && typeof err === "object" && "errorFields" in err) return;
      console.error(err);
      message.error(isNew ? t("messages.createFailed") : t("messages.saveFailed"));
    } finally {
      setSaving(false);
    }
  };

  const handleCancelEdit = () => {
    if (isNew) {
      navigate("/suppliers");
    } else {
      setEditing(false);
      infoForm.resetFields();
    }
  };

  // --- Cert modal ---
  const openCertModal = (cert?: SupplierCertification) => {
    setCertEditing(cert ?? null);
    if (cert) {
      certForm.setFieldsValue({
        cert_type: cert.cert_type,
        cert_no: cert.cert_no,
        issued_by: cert.issued_by,
        issue_date: cert.issue_date ? dayjs(cert.issue_date) : null,
        expiry_date: cert.expiry_date ? dayjs(cert.expiry_date) : null,
        file_url: cert.file_url,
        manufacturing_site: cert.manufacturing_site,
        activity_scope: cert.activity_scope,
        verification_status: cert.verification_status,
        verification_ref: cert.verification_ref,
      });
    } else {
      certForm.resetFields();
    }
    setCertModalOpen(true);
  };

  const handleCertSave = async () => {
    if (!id) return;
    try {
      const values = await certForm.validateFields();
      setCertSaving(true);
      const payload = {
        ...values,
        issue_date: values.issue_date ? values.issue_date.format("YYYY-MM-DD") : null,
        expiry_date: values.expiry_date ? values.expiry_date.format("YYYY-MM-DD") : null,
      };
      if (certEditing) {
        await updateCertification(id, certEditing.cert_id, payload);
        message.success(t("messages.certUpdateSuccess"));
      } else {
        await createCertification(id, payload);
        message.success(t("messages.certAddSuccess"));
      }
      setCertModalOpen(false);
      await loadCerts();
    } catch (err: unknown) {
      if (err && typeof err === "object" && "errorFields" in err) return; // Ant Design form validation error
      console.error(err);
      message.error(t("messages.certSaveFailed"));
    } finally {
      setCertSaving(false);
    }
  };

  const handleDeleteCert = async (certId: string) => {
    if (!id) return;
    try {
      await deleteCertification(id, certId);
      message.success(t("messages.certDeleteSuccess"));
      await loadCerts();
    } catch {
      message.error(t("messages.certDeleteFailed"));
    }
  };

  // --- Eval form (inline) ---

  const handleEvalValuesChange = () => {
    const vals = evalForm.getFieldsValue();
    const q = vals.quality_score ?? 0;
    const d = vals.delivery_score ?? 0;
    const s = vals.service_score ?? 0;
    setEvalPreview(calcBaseScore(q, d, s));
  };

  const handleEvalSave = async () => {
    if (!id) return;
    try {
      const values = await evalForm.validateFields();
      setEvalSaving(true);
      const payload = { ...values, status: "pending_review" as const };
      await createEvaluation(id, payload);
      message.success(t("messages.evalSubmitSuccess"));
      evalForm.resetFields();
      evalForm.setFieldsValue({ quality_score: 80, delivery_score: 80, service_score: 80 });
      setEvalPreview(calcBaseScore(80, 80, 80));
      await loadEvals();
    } catch (err: unknown) {
      if (err && typeof err === "object" && "errorFields" in err) return; // Ant Design form validation error
      console.error(err);
      message.error(t("messages.evalSubmitFailed"));
    } finally {
      setEvalSaving(false);
    }
  };

  const reviewEvaluation = async (evaluation: SupplierEvaluation, action: "submit" | "approve" | "return", reason?: string) => {
    if (!id || !evaluation.version) return;
    setEvalSaving(true);
    try {
      await decideSupplierEvaluation(id, evaluation.eval_id, { action, version: evaluation.version, reason });
      setEvaluationToReturn(undefined);
      setEvaluationReturnReason("");
      await loadEvals();
    } catch {
      message.error(t("messages.operationFailed"));
    } finally {
      setEvalSaving(false);
    }
  };

  const handleReject = async () => {
    if (!id) return;
    setTransitioning(true);
    try {
      await rejectSupplier(id, rejectReason, supplier?.updated_at);
      message.success(t("messages.rejectSuccess"));
      setRejectModalVisible(false);
      setRejectReason("");
      loadSupplier();
    } catch {
      message.error(t("messages.operationFailed"));
    } finally {
      setTransitioning(false);
    }
  };

  if (loading) {
    return (
      <div style={{ textAlign: "center", padding: 80 }}>
        <Spin size="large" />
      </div>
    );
  }

  if (!supplier && !isNew) {
    return <div style={{ padding: 24 }}>{t("messages.supplierNotFound")}</div>;
  }

  const statusInfo = supplier
    ? (STATUS_MAP[supplier.status] ?? { label: supplier.status, color: "default" })
    : { label: t("messages.new"), color: "processing" };

  // Cert table columns
  const certColumns = [
    { title: t("table.certType"), dataIndex: "cert_type", key: "cert_type" },
    { title: t("table.certNo"), dataIndex: "cert_no", key: "cert_no" },
    { title: t("table.issuedBy"), dataIndex: "issued_by", key: "issued_by" },
    { title: t("identity.manufacturingSite"), dataIndex: "manufacturing_site", key: "manufacturing_site" },
    { title: t("admission.fields.activity_scope"), dataIndex: "activity_scope", key: "activity_scope" },
    { title: t("admission.fields.verification_status"), dataIndex: "verification_status", key: "verification_status",
      render: (value?: string) => value ? t(`admission.certificateStatus.${value}`) : "—" },
    {
      title: t("table.issueDate"),
      dataIndex: "issue_date",
      key: "issue_date",
      render: (v: string | null) => (v ? dayjs(v).format("YYYY-MM-DD") : "-"),
    },
    {
      title: t("table.expiryDate"),
      dataIndex: "expiry_date",
      key: "expiry_date",
      render: (v: string | null) => {
        if (!v) return "-";
        const daysLeft = dayjs(v).diff(dayjs(), "day");
        const isExpiringSoon = daysLeft <= 30;
        return (
          <span style={isExpiringSoon ? { color: "var(--qf-red)", fontWeight: 500 } : {}}>
            {dayjs(v).format("YYYY-MM-DD")}
            {isExpiringSoon && daysLeft >= 0 && (
              <span style={{ marginLeft: 4, fontSize: 12 }}>({t("messages.daysLeft", { days: daysLeft })})</span>
            )}
            {daysLeft < 0 && <span style={{ marginLeft: 4, fontSize: 12 }}>({t("messages.expired")})</span>}
          </span>
        );
      },
    },
    ...(canEdit('supplier')
      ? [
          {
            title: t("table.operations"),
            key: "action",
            render: (_: unknown, record: SupplierCertification) => (
              <Space>
                <Button
                  size="small"
                  icon={<EditOutlined />}
                  onClick={() => openCertModal(record)}
                >
                  {t("table.edit")}
                </Button>
                <Popconfirm
                  title={t("messages.confirmDeleteCert")}
                  onConfirm={() => handleDeleteCert(record.cert_id)}
                >
                  <Button size="small" danger icon={<DeleteOutlined />}>
                    {t("table.delete")}
                  </Button>
                </Popconfirm>
              </Space>
            ),
          },
        ]
      : []),
  ];

  const tabItems = [
    {
      key: "info",
      label: t("tabs.basicInfo"),
      children: (
        <Card
          extra={
            canEdit('supplier') && (
              <Space>
                {editing ? (
                  <>
                    <Button onClick={handleCancelEdit}>{tc("actions.cancel")}</Button>
                    <Button type="primary" loading={saving} onClick={handleSaveInfo}>
                      {tc("actions.save")}
                    </Button>
                  </>
                ) : (
                  <Button icon={<EditOutlined />} onClick={() => setEditing(true)}>
                    {t("table.edit")}
                  </Button>
                )}
              </Space>
            )
          }
        >
          {supplier?.reject_reason && (
            <div
              style={{
                background: "var(--qf-red-dim)",
                border: "1px solid var(--qf-red)",
                borderRadius: 6,
                padding: "8px 12px",
                marginBottom: 16,
                color: "var(--qf-red)",
              }}
            >
              <strong>{t("messages.rejectReason")}：</strong>
              {supplier.reject_reason}
            </div>
          )}
          {editing ? (
            <Form form={infoForm} layout="vertical">
              <Row gutter={16}>
                <Col xs={24} lg={12}>
                  <Form.Item label={t("form.supplierName")} name="name" rules={[{ required: true, message: t("form.enterName") }]}>
                    <Input />
                  </Form.Item>
                </Col>
                <Col xs={24} lg={12}>
                  <Form.Item label={t("form.shortName")} name="short_name" rules={[{ required: true, message: t("form.enterShortName") }]}>
                    <Input />
                  </Form.Item>
                </Col>
              </Row>
              <Row gutter={16}>
                <Col xs={24} lg={8}>
                  <Form.Item label={t("form.contactName")} name="contact_name">
                    <Input />
                  </Form.Item>
                </Col>
                <Col xs={24} lg={8}>
                  <Form.Item label={t("form.contactPhone")} name="contact_phone">
                    <Input />
                  </Form.Item>
                </Col>
                <Col xs={24} lg={8}>
                  <Form.Item label={t("form.contactEmail")} name="contact_email">
                    <Input />
                  </Form.Item>
                </Col>
              </Row>
              <Form.Item label={t("form.address")} name="address">
                <Input />
              </Form.Item>
              {isNew && (
                <Row gutter={16}>
                  <Col xs={24} lg={8}><Form.Item label={t("identity.creditCode")} name="unified_credit_code"><Input maxLength={30} /></Form.Item></Col>
                  <Col xs={24} lg={8}><Form.Item label={t("identity.externalCode")} name="external_supplier_code"><Input maxLength={100} /></Form.Item></Col>
                </Row>
              )}
              <Form.Item label={t("identity.manufacturingSite")} name="manufacturing_site"><Input maxLength={255} /></Form.Item>
              <Form.Item label={t("form.productScope")} name="product_scope">
                <TextArea rows={3} />
              </Form.Item>
              {supplier && ["approved", "suspended"].includes(supplier.status) && (
                <Form.Item label={t("admission.fields.change_reason")} name="change_reason"><Input maxLength={500} /></Form.Item>
              )}
              {canViewAudits && supplier?.status === "audit_required" && (
                <Form.Item label={t("form.auditPlan")} name="audit_plan_id" normalize={value => value ?? null}>
                  <Select allowClear placeholder={t("form.selectAuditPlan")}>
                    {auditPlans.map((p) => (
                      <Option key={p.audit_id} value={p.audit_id}>
                        {p.plan_no}
                      </Option>
                    ))}
                  </Select>
                </Form.Item>
              )}
            </Form>
          ) : supplier && (
            <Row gutter={[16, 8]}>
              <Col xs={24} lg={12}>
                <Text type="secondary">{t("detail.supplierNo")}</Text>
                <div>{supplier.supplier_no}</div>
              </Col>
              <Col xs={24} lg={12}>
                <Text type="secondary">{t("detail.supplierName")}</Text>
                <div>{supplier.name}</div>
              </Col>
              <Col xs={24} lg={12}>
                <Text type="secondary">{t("detail.shortName")}</Text>
                <div>{supplier.short_name}</div>
              </Col>
              <Col xs={24} lg={12}>
                <Text type="secondary">{t("identity.manufacturingSite")}</Text>
                <div>{supplier.manufacturing_site ?? "—"}</div>
              </Col>
              {supplier.unified_credit_code && <Col xs={24} lg={12}>
                <Text type="secondary">{t("identity.creditCode")}</Text>
                <div>{supplier.unified_credit_code}</div>
              </Col>}
              {supplier.external_supplier_code && <Col xs={24} lg={12}>
                <Text type="secondary">{t("identity.externalCode")}</Text>
                <div>{supplier.external_supplier_code}</div>
              </Col>}
              <Col xs={24} lg={12}>
                <Text type="secondary">{t("detail.contactName")}</Text>
                <div>{supplier.contact_name ?? "-"}</div>
              </Col>
              <Col xs={24} lg={8}>
                <Text type="secondary">{t("detail.contactPhone")}</Text>
                <div>{supplier.contact_phone ?? "-"}</div>
              </Col>
              <Col xs={24} lg={8}>
                <Text type="secondary">{t("detail.contactEmail")}</Text>
                <div>{supplier.contact_email ?? "-"}</div>
              </Col>
              <Col span={24}>
                <Text type="secondary">{t("detail.address")}</Text>
                <div>{supplier.address ?? "-"}</div>
              </Col>
              <Col span={24}>
                <Text type="secondary">{t("detail.productScope")}</Text>
                <div style={{ whiteSpace: "pre-wrap" }}>{supplier.product_scope ?? "-"}</div>
              </Col>
              {supplier.approval_scope && supplier.approval && (
                <Col span={24}>
                  <DataCard title={t("admission.approvedScope")}>
                    <Space direction="vertical" size="small">
                      <Text>{supplier.approval.approval_no} · {supplier.approval.approver}</Text>
                      <Text>{supplier.approval_scope.manufacturing_site} · {supplier.approval_scope.product_line_code}</Text>
                      <Text>{supplier.approval_scope.part_no} · {supplier.approval_scope.part_revision} · {supplier.approval_scope.customer_name}</Text>
                      <Text>{supplier.approval_scope.effective_from} ~ {supplier.approval_scope.effective_to}</Text>
                      {supplier.approval.audit && <Text>{t("form.auditPlan")} · {supplier.approval.audit.number}</Text>}
                      {supplier.approval.ppap && <Text>PPAP · {supplier.approval.ppap.number}</Text>}
                    </Space>
                  </DataCard>
                </Col>
              )}
              {!!supplier.pending_changes?.length && (
                <Col span={24}>
                  <DataCard title={t("admission.pendingChanges")}>
                    <List dataSource={supplier.pending_changes} renderItem={item => (
                      <List.Item>{dayjs(item.requested_at).format("YYYY-MM-DD HH:mm")} · {item.reason} ·{" "}
                        {Object.values(item.fields).map(field => `${field.before ?? "—"} → ${field.after}`).join(" / ")}
                      </List.Item>
                    )} />
                  </DataCard>
                </Col>
              )}
              {supplier.suspension && supplier.status === "suspended" && (
                <Col span={24}>
                  <Text type="secondary">{t("admission.fields.effective_at")}</Text>
                  <div>{dayjs(supplier.suspension.effective_at).format("YYYY-MM-DD HH:mm")}</div>
                  <Text type="secondary">{t("admission.fields.in_transit_disposition")}</Text>
                  <div>{supplier.suspension.in_transit_disposition}</div>
                </Col>
              )}
              {canViewAudits && supplier?.status === "audit_required" && (
                <Col span={24}>
                  <Text type="secondary">{t("detail.auditPlan")}</Text>
                  <div>
                    {auditPlans.find((p) => p.audit_id === supplier.audit_plan_id)?.plan_no ??
                      t("messages.notSpecified")}
                  </div>
                </Col>
              )}
              <Col xs={24} lg={12}>
                <Text type="secondary">{t("detail.createdAt")}</Text>
                <div>{dayjs(supplier.created_at).format("YYYY-MM-DD HH:mm")}</div>
              </Col>
              <Col xs={24} lg={12}>
                <Text type="secondary">{t("detail.updatedAt")}</Text>
                <div>{dayjs(supplier.updated_at).format("YYYY-MM-DD HH:mm")}</div>
              </Col>
            </Row>
          )}
        </Card>
      ),
    },
    {
      key: "certs",
      label: t("tabs.certificates"),
      children: (
        <Card
          extra={
            canEdit('supplier') && (
              <Button
                type="primary"
                icon={<PlusOutlined />}
                onClick={() => openCertModal()}
              >
                {t("modal.addCert")}
              </Button>
            )
          }
        >
          <Table
            className="qf-table"
            loading={certsLoading}
            dataSource={certs}
            rowKey="cert_id"
            columns={certColumns}
            pagination={false}
            size="middle"
            onRow={(record) => {
              const daysLeft = record.expiry_date
                ? dayjs(record.expiry_date).diff(dayjs(), "day")
                : null;
              return {
                style: daysLeft !== null && daysLeft <= 30 ? { background: "var(--qf-red-dim)" } : {},
              };
            }}
          />
        </Card>
      ),
    },
    {
      key: "evals",
      label: t("tabs.evaluations"),
      children: (
        <Row gutter={24}>
          {/* Left: history list */}
          <Col xs={24} lg={12}>
            <Card title={t("detail.evalHistory")} size="small">
              {evalsLoading ? (
                <div style={{ textAlign: "center", padding: 40 }}>
                  <Spin />
                </div>
              ) : evals.length === 0 ? (
                <div style={{ textAlign: "center", color: "#999", padding: 40 }}>{t("messages.noEvalRecords")}</div>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
                  {evals.map((ev) => (
                    <Card
                      key={ev.eval_id}
                      size="small"
                      title={
                        <Space>
                          <span>{ev.eval_period}</span>
                          <Tag color={GRADE_COLORS[ev.grade]}>{t("detail.grade", { grade: ev.grade })}</Tag>
                          <span style={{ fontWeight: 400, color: "var(--qf-text-secondary)" }}>
                            {t("detail.totalScore", { score: ev.total_score })}
                          </span>
                          <Tag>{t(`form.${ev.eval_type}`)}</Tag>
                          <Tag>{t(`review.${ev.status}`)}</Tag>
                          {ev.rule_version && <Tag>{ev.rule_version}</Tag>}
                        </Space>
                      }
                      extra={ev.status === "pending_review" && canApprove("supplier") ? (
                        <Space>
                          <Button loading={evalSaving} onClick={() => reviewEvaluation(ev, "approve")}>{t("review.approve")}</Button>
                          <Button onClick={() => setEvaluationToReturn(ev)}>{t("review.return")}</Button>
                        </Space>
                      ) : ev.status === "draft" && (ev.evaluated_by === user?.user_id || canApprove("supplier")) ? (
                        <Button loading={evalSaving} onClick={() => reviewEvaluation(ev, "submit")}>{t("detail.submitEvaluation")}</Button>
                      ) : undefined}
                    >
                      <Row gutter={16}>
                        <Col xs={24} lg={8}>
                          <Text type="secondary">{t("detail.qualityScore")}</Text>
                          <div>{ev.quality_score}</div>
                        </Col>
                        <Col xs={24} lg={8}>
                          <Text type="secondary">{t("detail.deliveryScore")}</Text>
                          <div>{ev.delivery_score}</div>
                        </Col>
                        <Col xs={24} lg={8}>
                          <Text type="secondary">{t("detail.serviceScore")}</Text>
                          <div>{ev.service_score}</div>
                        </Col>
                        <Col xs={24} lg={8}>
                          <Text type="secondary">{t("detail.evalTime")}</Text>
                          <div>{dayjs(ev.created_at).format("YYYY-MM-DD")}</div>
                        </Col>
                        {(ev.capa_count > 0 || ev.finding_count > 0 || ev.premium_freight_count > 0 || ev.customer_disruption_count > 0) && (
                          <>
                            <Col xs={24} lg={8}>
                              <Text type="secondary">{t("detail.capaCount")}</Text>
                              <div>{ev.capa_count}</div>
                            </Col>
                            <Col xs={24} lg={8}>
                              <Text type="secondary">{t("detail.findingCount")}</Text>
                              <div>{ev.finding_count}</div>
                            </Col>
                            {(ev.premium_freight_count > 0 || ev.customer_disruption_count > 0) && (
                              <>
                                <Col xs={24} lg={8}>
                                  <Text type="secondary">{t("detail.premiumFreight")}</Text>
                                  <div>{ev.premium_freight_count}</div>
                                </Col>
                                <Col xs={24} lg={8}>
                                  <Text type="secondary">{t("detail.customerDisruption")}</Text>
                                  <div>{ev.customer_disruption_count}</div>
                                </Col>
                              </>
                            )}
                          </>
                        )}
                        {ev.notes && (
                          <Col span={24}>
                            <Text type="secondary">{t("detail.remarks")}</Text>
                            <div>{ev.notes}</div>
                          </Col>
                        )}
                        {ev.review_history?.map(entry => (
                          <Col span={24} key={entry.decided_at}>
                            <Text type="secondary">
                              {t(`review.actions.${entry.action}`)} · {dayjs(entry.decided_at).format("YYYY-MM-DD HH:mm")}
                              {entry.reason ? ` · ${entry.reason}` : ""}
                            </Text>
                          </Col>
                        ))}
                      </Row>
                    </Card>
                  ))}
                </div>
              )}
            </Card>
          </Col>

          {/* Right: inline create form */}
          {canEdit('supplier') && (
            <Col xs={24} lg={12}>
              <Card title={t("detail.newEvaluation")} size="small">
                <Form
                  form={evalForm}
                  layout="vertical"
                  onValuesChange={handleEvalValuesChange}
                  initialValues={{
                    quality_score: 80,
                    delivery_score: 80,
                    service_score: 80,
                  }}
                >
                  <Row gutter={16}>
                    <Col xs={24} lg={12}>
                      <Form.Item
                        label={t("form.evalPeriod")}
                        name="eval_period"
                        rules={[{ required: true, message: t("form.enterEvalPeriod") }]}
                      >
                        <Input placeholder={t("form.evalPeriodPlaceholder")} />
                      </Form.Item>
                    </Col>
                    <Col xs={24} lg={12}>
                      <Form.Item
                        label={t("form.evalType")}
                        name="eval_type"
                        rules={[{ required: true, message: t("form.selectEvalType") }]}
                      >
                        <Select>
                          <Option value="quarterly">{t("form.quarterly")}</Option>
                          <Option value="annual">{t("form.annual")}</Option>
                        </Select>
                      </Form.Item>
                    </Col>
                  </Row>

                  <Form.Item label={t("form.qualityScore", { score: evalForm.getFieldValue("quality_score") ?? 80 })} name="quality_score">
                    <Slider min={0} max={100} />
                  </Form.Item>
                  <Form.Item label={t("form.deliveryScore", { score: evalForm.getFieldValue("delivery_score") ?? 80 })} name="delivery_score">
                    <Slider min={0} max={100} />
                  </Form.Item>
                  <Form.Item label={t("form.serviceScore", { score: evalForm.getFieldValue("service_score") ?? 80 })} name="service_score">
                    <Slider min={0} max={100} />
                  </Form.Item>

                  <Row gutter={16}>
                    <Col xs={24} lg={12}>
                      <Form.Item label={t("form.capaCount")} name="capa_count" initialValue={0}>
                        <InputNumber min={0} style={{ width: "100%" }} />
                      </Form.Item>
                    </Col>
                    <Col xs={24} lg={12}>
                      <Form.Item label={t("form.findingCount")} name="finding_count" initialValue={0}>
                        <InputNumber min={0} style={{ width: "100%" }} />
                      </Form.Item>
                    </Col>
                  </Row>
                  <Row gutter={16}>
                    <Col xs={24} lg={12}>
                      <Form.Item label={t("form.premiumFreightCount")} name="premium_freight_count" initialValue={0}>
                        <InputNumber min={0} style={{ width: "100%" }} />
                      </Form.Item>
                    </Col>
                    <Col xs={24} lg={12}>
                      <Form.Item label={t("form.customerDisruptionCount")} name="customer_disruption_count" initialValue={0}>
                        <InputNumber min={0} style={{ width: "100%" }} />
                      </Form.Item>
                    </Col>
                  </Row>

                  <Form.Item label={t("form.notes")} name="notes">
                    <TextArea rows={2} />
                  </Form.Item>

                  {evalPreview !== null && (
                    <div
                      style={{
                        background: "var(--qf-green-dim)",
                        border: "1px solid var(--qf-green)",
                        borderRadius: 6,
                        padding: "10px 16px",
                        marginBottom: 12,
                      }}
                    >
                      {t("messages.estimatedScore")}<strong>{evalPreview}</strong>
                    </div>
                  )}

                  <Form.Item>
                    <Button
                      type="primary"
                      loading={evalSaving}
                      onClick={handleEvalSave}
                      block
                    >
                      {t("detail.submitEvaluation")}
                    </Button>
                  </Form.Item>
                </Form>
              </Card>
            </Col>
          )}
        </Row>
      ),
    },
    {
      key: "complaints",
      label: t("tabs.complaints", { count: relatedData.complaints.length }),
      children: (
        <List
          dataSource={relatedData.complaints}
          locale={{ emptyText: t("messages.noRelatedComplaints") }}
          renderItem={(item) => (
            <List.Item
              style={{ cursor: "pointer" }}
              onClick={() => navigate(`/customer-quality/complaints/${item.id}`)}
            >
              <List.Item.Meta title={item.no} />
              <StatusBadge status={["open", "investigating"].includes(item.status) ? "warning" : item.status === "closed" ? "success" : "info"}>{item.status}</StatusBadge>
            </List.Item>
          )}
        />
      ),
    },
    {
      key: "iqc",
      label: t("tabs.iqcRejects", { count: relatedData.iqc_rejects.length }),
      children: (
        <List
          dataSource={relatedData.iqc_rejects}
          locale={{ emptyText: t("messages.noIqcRejectRecords") }}
          renderItem={(item) => (
            <List.Item
              style={{ cursor: "pointer" }}
              onClick={() => navigate(`/iqc/inspections/${item.id}`)}
            >
              <List.Item.Meta title={item.no} />
              <StatusBadge status="error">{item.result}</StatusBadge>
            </List.Item>
          )}
        />
      ),
    },
    {
      key: "scars",
      label: t("tabs.scars", { count: relatedData.scars.length }),
      children: (
        <List
          dataSource={relatedData.scars}
          locale={{ emptyText: t("messages.noScarRecords") }}
          renderItem={(item) => (
            <List.Item
              style={{ cursor: "pointer" }}
              onClick={() => navigate(`/scars/${item.id}`)}
            >
              <List.Item.Meta title={item.no} />
              <StatusBadge status={item.status}>{item.status}</StatusBadge>
            </List.Item>
          )}
        />
      ),
    },
  ];

  return (
    <PageShell
      title={
        isNew ? t("messages.newSupplier") : (
          <Space size={12}>
            {supplier!.name}
            <StatusBadge status={statusInfo.color}>{statusInfo.label}</StatusBadge>
          </Space>
        )
      }
      subtitle={isNew ? undefined : supplier!.supplier_no}
      actions={
        <Space>
          <Button icon={<ArrowLeftOutlined />} onClick={() => navigate("/suppliers")}>
            {t("messages.back")}
          </Button>
          {!isNew && supplier && canApprove('supplier') && (
            <>
              {supplier.status === "pending_review" && (
                <>
                  <Button type="primary" loading={transitioning} onClick={() => setDecision("screen")}>{t("admission.actions.screen")}</Button>
                  <Button danger loading={transitioning} onClick={() => { setRejectReason(""); setRejectModalVisible(true); }}>{t("messages.reject")}</Button>
                </>
              )}
              {supplier.status === "audit_required" && (
                <>
                  <Button type="primary" loading={transitioning} onClick={() => setDecision("approve")}>{t("admission.actions.approve")}</Button>
                  <Button danger loading={transitioning} onClick={() => { setRejectReason(""); setRejectModalVisible(true); }}>{t("messages.reject")}</Button>
                </>
              )}
              {supplier.status === "approved" && (
                <Button danger loading={transitioning} onClick={() => setDecision("suspend")}>{t("messages.suspend")}</Button>
              )}
              {supplier.status === "suspended" && (
                <Button type="primary" loading={transitioning} onClick={() => setDecision("restore")}>{t("messages.resume")}</Button>
              )}
            </>
          )}
        </Space>
      }
    >
      {!isNew && (
        <Card style={{ marginBottom: 16 }}>
          <Steps
            current={statusToStep(supplier!.status)}
            status={
              supplier!.status === "rejected" || supplier!.status === "suspended"
                ? "error"
                : "process"
            }
            items={[
              { title: t("messages.pending") },
              { title: t("messages.productAudit") },
              { title: supplier!.status === "rejected" ? t("messages.rejected") : t("messages.approved") },
            ]}
          />
        </Card>
      )}

      {/* Hidden evalForm to keep useForm connected when tab not rendered */}
      {isNew && (
        <div style={{ display: "none" }}>
          <Form form={evalForm} />
        </div>
      )}

      {/* Tabs */}
      <DataCard title={t("tabs.supplierDetail")} noPadding>
        <Tabs items={isNew ? tabItems.filter(t => t.key === "info") : tabItems} />
      </DataCard>

      {evaluationToReturn && <Modal title={t("review.return")} open
        onCancel={() => { setEvaluationToReturn(undefined); setEvaluationReturnReason(""); }}
        onOk={() => reviewEvaluation(evaluationToReturn, "return", evaluationReturnReason)}
        okButtonProps={{ disabled: !evaluationReturnReason.trim() }} confirmLoading={evalSaving}>
        <Input.TextArea rows={3} maxLength={500} aria-label={t("review.reason")} placeholder={t("review.reason")}
          value={evaluationReturnReason} onChange={event => setEvaluationReturnReason(event.target.value)} />
      </Modal>}

      {/* Certification Modal */}
      {!certModalOpen && (
        <div style={{ display: "none" }}>
          <Form form={certForm} />
        </div>
      )}
      <Modal
        title={certEditing ? t("modal.editCert") : t("modal.addCert")}
        open={certModalOpen}
        onCancel={() => setCertModalOpen(false)}
        onOk={handleCertSave}
        confirmLoading={certSaving}
        okText={tc("actions.save")}
        cancelText={tc("actions.cancel")}
        destroyOnHidden
      >
        <Form form={certForm} layout="vertical">
          <Form.Item
            label={t("form.certType")}
            name="cert_type"
            rules={[{ required: true, message: t("form.enterCertType") }]}
          >
            <Input placeholder={t("form.certTypePlaceholder")} />
          </Form.Item>
          <Form.Item
            label={t("form.certNo")}
            name="cert_no"
            rules={[{ required: true, message: t("form.enterCertNo") }]}
          >
            <Input />
          </Form.Item>
          <Form.Item label={t("form.issuedBy")} name="issued_by">
            <Input />
          </Form.Item>
          <Form.Item label={t("identity.manufacturingSite")} name="manufacturing_site"><Input maxLength={255} /></Form.Item>
          <Form.Item label={t("admission.fields.activity_scope")} name="activity_scope"><Input maxLength={500} /></Form.Item>
          <Form.Item label={t("admission.fields.file_url")} name="file_url"><Input maxLength={500} /></Form.Item>
          <Form.Item label={t("admission.fields.verification_status")} name="verification_status">
            <Select options={["pending", "verified", "revoked"].map(value => ({ value, label: t(`admission.certificateStatus.${value}`) }))} />
          </Form.Item>
          <Form.Item label={t("admission.fields.verification_ref")} name="verification_ref"><Input maxLength={500} /></Form.Item>
          <Row gutter={16}>
            <Col xs={24} lg={12}>
              <Form.Item label={t("form.issueDate")} name="issue_date">
                <DatePicker style={{ width: "100%" }} />
              </Form.Item>
            </Col>
            <Col xs={24} lg={12}>
              <Form.Item label={t("form.expiryDate")} name="expiry_date">
                <DatePicker style={{ width: "100%" }} />
              </Form.Item>
            </Col>
          </Row>
        </Form>
      </Modal>

      {/* Reject Modal */}
      <Modal
        title={t("messages.rejectReason")}
        open={rejectModalVisible}
        onCancel={() => setRejectModalVisible(false)}
        onOk={handleReject}
        confirmLoading={transitioning}
        okText={t("messages.confirmReject")}
        cancelText={tc("actions.cancel")}
        okButtonProps={{ danger: true }}
      >
        <TextArea
          rows={4}
          placeholder={t("messages.enterRejectReason")}
          value={rejectReason}
          onChange={(e) => setRejectReason(e.target.value)}
        />
      </Modal>

      {supplier && decision && (
        <SupplierDecisionModal supplier={supplier} action={decision} audits={auditPlans} certificates={certs}
          scars={relatedData.scars} onClose={() => setDecision(undefined)}
          onSaved={record => { setSupplier(record); setDecision(undefined); }} />
      )}
    </PageShell>
  );
}
