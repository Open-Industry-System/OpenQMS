import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Table, Tabs, Button, Select, Space, Modal, Form, Input, DatePicker, message } from "antd";
import { PlusOutlined } from "@ant-design/icons";
import { useTranslation } from "react-i18next";
import { listSCARs, createSCAR } from "../../api/scar";
import { listSuppliers } from "../../api/supplier";
import { listInspections } from "../../api/iqc";
import type { IqcInspection, SupplierSCAR, SCARListResponse, Supplier } from "../../types";
import PageShell from "../../components/design/PageShell";
import DataCard from "../../components/design/DataCard";
import StatusBadge from "../../components/design/StatusBadge";
import { usePermission } from "../../hooks/usePermission";
import { useProductLineStore } from "../../store/productLineStore";

const STATUS_TABS = [
  { key: "all", label: "全部" },
  { key: "draft", label: "草稿" },
  { key: "pending", label: "待处理" },
  { key: "responded", label: "已回复" },
  { key: "verified", label: "已验证" },
  { key: "closed", label: "已关闭" },
];

const STATUS_MAP: Record<string, string | undefined> = {
  all: undefined,
  draft: "draft",
  pending: "open,in_progress",
  responded: "responded",
  verified: "verified",
  closed: "closed",
};

export const STATUS_LABELS: Record<string, string> = {
  pending_approval: "待审批",
  draft: "草稿",
  open: "待处理",
  in_progress: "处理中",
  responded: "已回复",
  verified: "已验证",
  closed: "已关闭",
};

export const STATUS_COLORS: Record<string, string> = {
  open: "default",
  in_progress: "processing",
  responded: "warning",
  verified: "success",
  closed: "default",
};

const statusVariant = (s: string): string => {
  if (["verified", "closed"].includes(s)) return "success";
  if (["responded", "in_progress"].includes(s)) return "warning";
  return "info";
};

export const SOURCE_LABELS: Record<string, string> = {
  iqc: "IQC拒收",
  complaint: "客诉",
  rma: "RMA",
  audit_finding: "供应商审核发现",
  risk_alert: "供应商风险预警",
  capa: "8D",
  manual: "手动创建",
};

export default function SCARListPage() {
  const { t } = useTranslation("scar");
  const { t: tc } = useTranslation("common");
  const { canCreate } = usePermission();
  const navigate = useNavigate();
  const [data, setData] = useState<SCARListResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [activeTab, setActiveTab] = useState("all");
  const [sourceType, setSourceType] = useState<string | undefined>();
  const [supplierId, setSupplierId] = useState<string | undefined>();
  const [page, setPage] = useState(1);
  const [createOpen, setCreateOpen] = useState(false);
  const [suppliers, setSuppliers] = useState<Supplier[]>([]);
  const [sourceInspections, setSourceInspections] = useState<IqcInspection[]>([]);
  const { productLines, selected: selectedProductLine } = useProductLineStore();
  const [form] = Form.useForm();
  const selectedSupplier = Form.useWatch("supplier_id", form);
  const draftLine = Form.useWatch("product_line_code", form);
  const recipient = suppliers.find(supplier => supplier.supplier_id === selectedSupplier);

  useEffect(() => {
    if (!selectedSupplier || !draftLine || !createOpen) return;
    let active = true;
    listInspections({ supplier_id: selectedSupplier, product_line_code: draftLine, status: "judged", inspection_result: "rejected", page_size: 100 })
      .then(result => { if (active) setSourceInspections(result.items); })
      .catch(() => { if (active) setSourceInspections([]); });
    return () => { active = false; };
  }, [createOpen, selectedSupplier, draftLine]);

  const loadData = async () => {
    setLoading(true);
    try {
      const result = await listSCARs({
        page,
        page_size: 20,
        status: STATUS_MAP[activeTab],
        source_type: sourceType,
        supplier_id: supplierId,
      });
      setData(result);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadData();
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeTab, sourceType, supplierId, page]);

  const handleCreate = async (values: Record<string, unknown>) => {
    const source = sourceInspections.find(item => item.inspection_id === values.source_id);
    const finding = (values.audit_finding_id as string | undefined)?.trim();
    const draft = await createSCAR({
      supplier_id: values.supplier_id as string,
      source_type: finding ? "audit_finding" : source ? "iqc" : "manual",
      source_id: finding || source?.inspection_id,
      description: values.description as string,
      product_line_code: values.product_line_code as string,
      requested_action: values.requested_action as string | undefined,
      due_date: values.due_date ? (values.due_date as { format: (f: string) => string }).format("YYYY-MM-DD") : undefined,
      manufacturing_site: values.manufacturing_site as string | undefined,
      part_revision: values.part_revision as string | undefined,
      part_no: !finding ? source?.part_no ?? undefined : undefined,
      process_scope: finding ? values.process_scope as string | undefined : undefined,
      evidence_refs: source && !finding ? [source.inspection_id] : undefined,
    });
    message.success(t("messages.createSuccess", "SCAR 创建成功"));
    setCreateOpen(false);
    form.resetFields();
    navigate(`/scars/${draft.scar_id}`);
  };

  const columns = [
    { title: t("table.scarNo", "SCAR编号"), dataIndex: "scar_no", key: "scar_no" },
    { title: t("table.supplier", "供应商"), dataIndex: "supplier_name", key: "supplier_name", render: (v: string) => v || "-" },
    {
      title: t("table.source", "来源"),
      dataIndex: "source_type",
      key: "source_type",
      render: (v: string) => SOURCE_LABELS[v] || v,
    },
    {
      title: t("table.status", "状态"),
      dataIndex: "status",
      key: "status",
      render: (s: string) => <StatusBadge status={statusVariant(s)}>{STATUS_LABELS[s] || s}</StatusBadge>,
    },
    { title: t("table.issuedDate", "发出日期"), dataIndex: "issued_date", key: "issued_date" },
    { title: t("table.dueDate", "到期日"), dataIndex: "due_date", key: "due_date", render: (v: string) => v || "-" },
    {
      title: t("table.operations", "操作"),
      key: "action",
      render: (_: unknown, record: SupplierSCAR) => (
        <Button type="link" onClick={() => navigate(`/scars/${record.scar_id}`)}>
          {tc("actions.view", "查看")}
        </Button>
      ),
    },
  ];

  return (
    <PageShell
      title={t("pageTitle.list", "SCAR 管理")}
      subtitle={t("pageTitle.subtitle", "供应商纠正措施请求")}
      actions={canCreate("scar") && (
        <Button type="primary" icon={<PlusOutlined />} onClick={() => {
          setCreateOpen(true);
          listSuppliers({ page_size: 20 }).then(result => setSuppliers(result.items)).catch(() => setSuppliers([]));
        }}>
          {t("actions.newScar", "新建 SCAR")}
        </Button>
      )}
    >
      <DataCard title={t("card.list", "SCAR 清单")}>
        <div style={{ display: "flex", flexWrap: "wrap", gap: 8, justifyContent: "space-between", marginBottom: 16 }}>
          <Tabs style={{ minWidth: 0, maxWidth: "100%" }} activeKey={activeTab} onChange={setActiveTab}
            items={STATUS_TABS.map(tab => ({ ...tab, label: t(`tabs.${tab.key}`, tab.label) }))} />
          <Space wrap>
            <Select
              allowClear
              showSearch
              filterOption={false}
              placeholder={t("table.supplier", "筛选供应商")}
              style={{ width: 160 }}
              onSearch={async (search) => {
                const res = await listSuppliers({ search, page_size: 20 });
                setSuppliers(res.items);
              }}
              onChange={(v) => { setSupplierId(v); setPage(1); }}
              options={suppliers.map((s) => ({ value: s.supplier_id, label: s.name }))}
            />
            <Select
              allowClear
              placeholder={t("table.source", "来源类型")}
              style={{ width: 120 }}
              onChange={(v) => { setSourceType(v); setPage(1); }}
              options={[
                { value: "iqc", label: t("source.iqc", "IQC拒收") },
                { value: "complaint", label: t("source.complaint", "客诉") },
                { value: "rma", label: t("source.rma", "RMA") },
                { value: "manual", label: t("source.manual", "手动创建") },
              ]}
            />
          </Space>
        </div>

        <Table
          className="qf-table"
          dataSource={data?.items || []}
          columns={columns}
          rowKey="scar_id"
          loading={loading}
          pagination={{
            current: page,
            pageSize: 20,
            total: data?.total || 0,
            onChange: setPage,
          }}
        />
      </DataCard>

      <Modal
        title={t("actions.newScar", "新建 SCAR")}
        open={createOpen}
        onCancel={() => setCreateOpen(false)}
        onOk={() => form.submit()}
        okText={t("issuance.saveDraft")}
        destroyOnHidden
      >
        <Form name="scar-create-draft" form={form} layout="vertical" initialValues={{ product_line_code: selectedProductLine ?? undefined }} onFinish={handleCreate}>
          <Form.Item name="supplier_id" label={t("descriptions.supplier", "供应商")} rules={[{ required: true, message: t("validation.supplierRequired", "请选择供应商") }]}>
            <Select
              showSearch
              filterOption={false}
              onSearch={async (search) => {
                const res = await listSuppliers({ search, page_size: 20 });
                setSuppliers(res.items);
              }}
              options={suppliers.map((s) => ({ value: s.supplier_id, label: `${s.supplier_no} - ${s.name}` }))}
              placeholder={t("table.supplier", "搜索供应商")}
              onChange={() => { setSourceInspections([]); form.setFieldValue("source_id", undefined); }}
            />
          </Form.Item>
          <Form.Item label={t("issuance.recipient")}>
            {recipient?.contact_email ? `${recipient.contact_name ?? ""} ${recipient.contact_email}` : t("issuance.recipientPending")}
          </Form.Item>
          <Form.Item name="product_line_code" label={t("descriptions.productLine")} rules={[{ required: true }]}>
            <Select options={productLines.map(line => ({ value: line.code, label: line.name }))}
              onChange={() => { setSourceInspections([]); form.setFieldValue("source_id", undefined); }} />
          </Form.Item>
          <Form.Item name="source_id" label={t("issuance.sourceInspection")}>
            <Select showSearch optionFilterProp="label" allowClear options={sourceInspections.map(item => ({
              value: item.inspection_id, label: `${item.inspection_no} · ${item.part_no ?? ""} · ${item.lot_no ?? ""}`,
            }))} />
          </Form.Item>
          <Form.Item name="audit_finding_id" label={t("issuance.auditFindingReference")}>
            <Input disabled={Boolean(form.getFieldValue("source_id"))} />
          </Form.Item>
          <Form.Item noStyle shouldUpdate={(old, current) => old.audit_finding_id !== current.audit_finding_id}>
            {({ getFieldValue }) => getFieldValue("audit_finding_id") && (
              <Form.Item name="process_scope" label={t("issuance.processScope")} rules={[{ required: true, whitespace: true }]}>
                <Input />
              </Form.Item>
            )}
          </Form.Item>
          <Form.Item name="manufacturing_site" label={t("reply.site")}><Input /></Form.Item>
          <Form.Item name="part_revision" label={t("verification.partRevision")}><Input /></Form.Item>
          <Form.Item name="description" label={t("descriptions.description", "问题描述")} rules={[{ required: true, message: t("validation.descriptionRequired", "请输入问题描述") }]}>
            <Input.TextArea rows={3} />
          </Form.Item>
          <Form.Item name="requested_action" label={t("descriptions.requestedAction", "要求措施")}>
            <Input.TextArea rows={2} />
          </Form.Item>
          <Form.Item name="due_date" label={t("descriptions.dueDate", "到期日")}>
            <DatePicker style={{ width: "100%" }} />
          </Form.Item>
        </Form>
      </Modal>
    </PageShell>
  );
}
