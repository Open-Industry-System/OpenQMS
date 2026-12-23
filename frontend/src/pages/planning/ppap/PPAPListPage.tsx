import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Table, Tabs, Button, Select, Modal, Form, Input, InputNumber, message, Row, Col, Tag, Space } from "antd";
import { PlusOutlined } from "@ant-design/icons";
import { useTranslation } from "react-i18next";
import { listPPAPs, createPPAP } from "../../../api/ppap";
import { listSuppliers } from "../../../api/supplier";
import type { PPAPCreate, PPAPSubmission, PPAPListResponse, Supplier } from "../../../types";
import { usePermission } from "../../../hooks/usePermission";
import { useProductLineStore } from "../../../store/productLineStore";
import PageShell from "../../../components/design/PageShell";
import DataCard from "../../../components/design/DataCard";
import StatusBadge from "../../../components/design/StatusBadge";

const STATUS_MAP: Record<string, string | undefined> = {
  all: undefined,
  draft: "draft",
  under_review: "under_review",
  approved: "approved",
  rejected: "rejected",
};

export function usePPAPLabels(t: (key: string) => string) {
  const statusTabs = [
    { key: "all", label: t("tab.all") },
    { key: "draft", label: t("tab.draft") },
    { key: "under_review", label: t("tab.underReview") },
    { key: "approved", label: t("tab.approved") },
    { key: "rejected", label: t("tab.rejected") },
  ];

  const statusColors: Record<string, string> = {
    draft: "default",
    under_review: "processing",
    approved: "success",
    rejected: "error",
  };

  const statusLabels: Record<string, string> = {
    draft: t("status.draft"),
    under_review: t("status.underReview"),
    approved: t("status.approved"),
    rejected: t("status.rejected"),
  };

  const levelLabels: Record<number, string> = {
    1: t("level.1"),
    2: t("level.2"),
    3: t("level.3"),
    4: t("level.4"),
    5: t("level.5"),
  };

  return { statusTabs, statusColors, statusLabels, levelLabels };
}

const statusVariant = (s: string): string => {
  if (s === "approved") return "success";
  if (s === "rejected") return "error";
  if (s === "under_review") return "warning";
  return "info";
};

export default function PPAPListPage() {
  const { t } = useTranslation("ppap");
  const { t: tc } = useTranslation("common");
  const navigate = useNavigate();
  const [data, setData] = useState<PPAPListResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [activeTab, setActiveTab] = useState("all");
  const [supplierId, setSupplierId] = useState<string | undefined>();
  const [page, setPage] = useState(1);
  const [createOpen, setCreateOpen] = useState(false);
  const [suppliers, setSuppliers] = useState<Supplier[]>([]);
  const [form] = Form.useForm();
  const [kpis, setKpis] = useState({ total: 0, pending: 0, approved: 0, rejected: 0 });
  const { canCreate } = usePermission();
  const productLines = useProductLineStore((state) => state.productLines);
  const activeProductLine = useProductLineStore((state) => state.selected);
  const direction = Form.useWatch("submission_direction", form);
  const outbound = direction === "outbound";

  const { statusTabs, statusColors, statusLabels, levelLabels } = usePPAPLabels(t);

  const loadData = async () => {
    setLoading(true);
    try {
      const result = await listPPAPs({ page, page_size: 20, status: STATUS_MAP[activeTab], supplier_id: supplierId });
      setData(result);
      // Load KPI counts in parallel
      const [all, draftR, underReviewR, approvedR, rejectedR] = await Promise.all([
        listPPAPs({ page: 1, page_size: 1 }),
        listPPAPs({ page: 1, page_size: 1, status: "draft" }),
        listPPAPs({ page: 1, page_size: 1, status: "under_review" }),
        listPPAPs({ page: 1, page_size: 1, status: "approved" }),
        listPPAPs({ page: 1, page_size: 1, status: "rejected" }),
      ]);
      setKpis({ total: all.total, pending: draftR.total + underReviewR.total, approved: approvedR.total, rejected: rejectedR.total });
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { loadData(); // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeTab, supplierId, page]);

  const handleCreate = async (values: PPAPCreate & { process?: string; tool?: string; cavities?: string }) => {
    const { process, tool, cavities, ...packageData } = values;
    await createPPAP({
      ...packageData,
      manufacturing_scope: packageData.submission_direction && process && tool && cavities
        ? { process: process.trim(), tool: tool.trim(), cavities: cavities.split(/[,，]/).map((value) => value.trim()).filter(Boolean) }
        : undefined,
    });
    message.success(t("message.createSuccess"));
    setCreateOpen(false);
    form.resetFields();
    loadData();
  };

  const columns = [
    { title: t("column.ppapNo"), dataIndex: "ppap_no", key: "ppap_no" },
    { title: t("column.supplier"), dataIndex: "supplier_name", key: "supplier_name", render: (v: string | null) => v || "-" },
    { title: t("column.partNo"), dataIndex: "part_no", key: "part_no" },
    { title: t("column.partName"), dataIndex: "part_name", key: "part_name" },
    {
      title: t("column.submissionLevel"),
      dataIndex: "submission_level",
      key: "submission_level",
      render: (v: number) => <StatusBadge status="info">{levelLabels[v] || v}</StatusBadge>,
    },
    {
      title: t("column.status"),
      dataIndex: "status",
      key: "status",
      render: (s: string) => <StatusBadge status={statusVariant(s)}>{statusLabels[s] || s}</StatusBadge>,
    },
    { title: t("column.revision"), dataIndex: "revision", key: "revision" },
    { title: t("column.createdAt"), dataIndex: "created_at", key: "created_at", render: (v: string) => v?.split("T")[0] || "-" },
    {
      title: t("column.action"),
      key: "action",
      render: (_: unknown, record: PPAPSubmission) => (
        <Button type="link" onClick={() => navigate(`/ppap/${record.submission_id}`)}>
          {tc("actions.view")}
        </Button>
      ),
    },
  ];

  return (
    <PageShell
      title={t("pageTitle.ppapManagement")}
      subtitle={t("pageTitle.ppapManagementSubtitle")}
      actions={
        canCreate("ppap") && <Button type="primary" icon={<PlusOutlined />} onClick={() => setCreateOpen(true)}>
          {t("pageTitle.newPPAP")}
        </Button>
      }
    >
      <Row gutter={[16, 16]} style={{ marginBottom: 16 }}>
        <Col xs={12} lg={6}><DataCard title={null}><div style={{ color: "#999" }}>{t("kpi.total")}</div><div style={{ fontSize: 24, fontWeight: 600 }}>{kpis.total}</div></DataCard></Col>
        <Col xs={12} lg={6}><DataCard title={null}><div style={{ color: "#999" }}>{t("kpi.pending")}</div><div style={{ fontSize: 24, fontWeight: 600, color: "#1677ff" }}>{kpis.pending}</div></DataCard></Col>
        <Col xs={12} lg={6}><DataCard title={null}><div style={{ color: "#999" }}>{t("kpi.approved")}</div><div style={{ fontSize: 24, fontWeight: 600, color: "#52c41a" }}>{kpis.approved}</div></DataCard></Col>
        <Col xs={12} lg={6}><DataCard title={null}><div style={{ color: "#999" }}>{t("kpi.rejected")}</div><div style={{ fontSize: 24, fontWeight: 600, color: "#ff4d4f" }}>{kpis.rejected}</div></DataCard></Col>
      </Row>

      <DataCard title={t("card.ppapList")}>
        <div style={{ display: "flex", flexWrap: "wrap", gap: 8, justifyContent: "space-between", marginBottom: 16 }}>
          <Tabs style={{ minWidth: 0, maxWidth: "100%" }} activeKey={activeTab} onChange={setActiveTab} items={statusTabs} />
          <Space wrap>
            <Select
              allowClear
              showSearch
              filterOption={false}
              placeholder={t("placeholder.searchSupplier")}
              style={{ width: 160 }}
              onSearch={async (search) => {
                const res = search ? await listSuppliers({ search, page_size: 20 }) : await listSuppliers({ page_size: 20 });
                setSuppliers(res.items);
              }}
              onChange={(v) => { setSupplierId(v); setPage(1); }}
              options={suppliers.map((s) => ({ value: s.supplier_id, label: s.name }))}
            />
          </Space>
        </div>

        <Table
          className="qf-table"
          dataSource={data?.items || []}
          columns={columns}
          rowKey="submission_id"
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
        title={t("pageTitle.newPPAP")}
        open={createOpen}
        onCancel={() => setCreateOpen(false)}
        onOk={() => form.submit()}
        destroyOnHidden
      >
        <Form form={form} layout="vertical" onFinish={handleCreate} initialValues={{ submission_level: 3, product_line_code: activeProductLine }}>
          <Form.Item name="supplier_id" label={t("form.supplier")} rules={[{ required: true, message: t("message.selectSupplier") }]}>
            <Select
              showSearch
              filterOption={false}
              onSearch={async (search) => {
                const res = search ? await listSuppliers({ search, page_size: 20 }) : await listSuppliers({ page_size: 20 });
                setSuppliers(res.items);
              }}
              options={suppliers.map((s) => ({ value: s.supplier_id, label: `${s.supplier_no} - ${s.name}` }))}
              placeholder={t("placeholder.searchSupplier")}
            />
          </Form.Item>
          <Form.Item name="part_no" label={t("form.partNo")} rules={[{ required: true, message: t("message.enterPartNo") }]}>
            <Input />
          </Form.Item>
          <Form.Item name="part_name" label={t("form.partName")} rules={[{ required: true, message: t("message.enterPartName") }]}>
            <Input />
          </Form.Item>
          <Form.Item name="submission_level" label={t("form.submissionLevel")} rules={[{ required: true }]}>
            <InputNumber min={1} max={5} style={{ width: "100%" }} />
          </Form.Item>
          <Form.Item name="product_line_code" label={t("form.productLine")} rules={[{ required: outbound }]}>
            <Select allowClear options={productLines.map((line) => ({ value: line.code, label: line.name }))} />
          </Form.Item>
          <Form.Item name="submission_direction" label={t("package.direction")}>
            <Select allowClear options={[
              { value: "inbound", label: t("package.inbound") }, { value: "outbound", label: t("package.outbound") },
            ]} />
          </Form.Item>
          <Form.Item name="customer_name" label={t("form.customerName")} rules={[{ required: outbound, whitespace: true }]}>
            <Input />
          </Form.Item>
          {direction && <>
            <Form.Item name="drawing_revision" label={t("package.drawingRevision")} rules={[{ required: true, whitespace: true }]}>
              <Input maxLength={80} />
            </Form.Item>
            <Form.Item name="manufacturing_site" label={t("customer.site")} rules={[{ required: true, whitespace: true }]}>
              <Input maxLength={200} />
            </Form.Item>
            <Form.Item name="process" label={t("customer.process")} rules={[{ required: true, whitespace: true }]}>
              <Input maxLength={100} />
            </Form.Item>
            <Form.Item name="tool" label={t("customer.tool")} rules={[{ required: true, whitespace: true }]}>
              <Input maxLength={100} />
            </Form.Item>
            <Form.Item name="cavities" label={t("customer.cavities")} rules={[{ required: true, whitespace: true }]}>
              <Input maxLength={200} />
            </Form.Item>
            <Form.Item name="submission_reason" label={t("customer.submissionReason")} rules={[{ required: true, whitespace: true }]}>
              <Input maxLength={300} />
            </Form.Item>
            <Form.Item name="trial_batch_no" label={t("package.trialBatch")} rules={[{ required: outbound, whitespace: true }]}>
              <Input maxLength={100} />
            </Form.Item>
            <Form.Item name="customer_requirement_version" label={t("package.customerRequirements")} rules={[{ required: outbound, whitespace: true }]}>
              <Input maxLength={100} />
            </Form.Item>
          </>}
        </Form>
      </Modal>
    </PageShell>
  );
}
