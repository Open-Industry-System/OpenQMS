import { useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { Table, Button, Modal, Form, Input, Select, DatePicker, App, Checkbox, Space } from "antd";
import { PlusOutlined, FileTextOutlined } from "@ant-design/icons";
import { useTranslation } from "react-i18next";
import { listCAPAs, createCAPA, listCapaSupplierOptions } from "../../api/capa";
import type { CAPAReport } from "../../types";
import { useProductLineStore } from "../../store/productLineStore";
import { usePermission } from "../../hooks/usePermission";
import { formatDateTime } from "../../utils/dateTime";
import { track } from "../../utils/a7s";
import PageShell from "../../components/design/PageShell";
import DataCard from "../../components/design/DataCard";
import StatusBadge from "../../components/design/StatusBadge";
import dayjs from "dayjs";

type CapaCreateForm = {
  title: string;
  document_no: string;
  severity: string;
  due_date?: dayjs.Dayjs;
  problem_description?: string;
  supplier_id?: string;
  track_source?: boolean;
  incident_number: string;
  incident_reference: string;
  part_no: string;
  part_revision: string;
  lot_no: string;
};

export default function CAPAListPage() {
  const { t } = useTranslation("capa");
  const { t: tc } = useTranslation("common");

  const statusLabels: Record<string, string> = {
    D1_TEAM: t("status.D1_TEAM"), D2_DESCRIPTION: t("status.D2_DESCRIPTION"),
    D3_INTERIM: t("status.D3_INTERIM"), D4_ROOT_CAUSE: t("status.D4_ROOT_CAUSE"),
    D5_CORRECTION: t("status.D5_CORRECTION"), D6_VERIFICATION: t("status.D6_VERIFICATION"),
    D7_PREVENTION: t("status.D7_PREVENTION"), D7_COMPLETED: t("status.D7_COMPLETED"),
    D8_GATE_PENDING: t("status.D8_GATE_PENDING"), D8_APPROVAL_PENDING: t("status.D8_APPROVAL_PENDING"),
    D8_CLOSURE: t("status.D8_CLOSURE"), ARCHIVED: t("status.ARCHIVED"),
  };

  const statusVariant = (s: string): string => {
    // StatusBadge 的 status 输入是 *alias 字符串*，经内部 switch 映射到 variant（success/warning/error/info/draft）。
    // 认识的 alias：success 类=approved/closed/done/completed/ok/pass；warning 类=in_review/rework/pending/processing/open；
    // error 类=high/fatal/critical/error/failed/reject/overdue；info 类=medium/normal/info。
    // 直接传 "success"/"warning" 不命中任何 case → 落 draft 变体。故返回 alias，而非 variant 名。
    if (["D8_CLOSURE", "ARCHIVED"].includes(s)) return "done";        // → success
    if (s === "D8_APPROVAL_PENDING") return "pending";                // → warning（待审批高亮）
    if (s === "OVERDUE") return "overdue";                            // → error
    if (["D7_COMPLETED", "D8_GATE_PENDING"].includes(s)) return "info";  // → info（进行中）
    return "processing";                                              // → warning（D1-D7 默认进行中）
  };

  const severityKeyToVariant: Record<string, string> = {
    fatal: "error", serious: "warning", general: "info", minor: "info",
  };
  const severityVariant = (s: string): string => {
    const keyMap: Record<string, string> = { "致命": "fatal", "严重": "serious", "一般": "general", "轻微": "minor" };
    return severityKeyToVariant[keyMap[s] || s] || "info";
  };
  const { message } = App.useApp();
  const [data, setData] = useState<CAPAReport[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [page, setPage] = useState(1);
  const [modalOpen, setModalOpen] = useState(false);
  const [suppliers, setSuppliers] = useState<Array<{ supplier_id: string; supplier_no: string; name: string }>>([]);
  const [supplierLoadError, setSupplierLoadError] = useState<string | null>(null);
  const supplierSearchSeq = useRef(0);
  const [form] = Form.useForm();
  const navigate = useNavigate();
  const productLine = useProductLineStore((s) => s.selected);
  const { canEdit } = usePermission();
  const [searchParams] = useSearchParams();

  useEffect(() => {
    // Prefetch first page so the dropdown is non-empty; further options load via remote search.
    listCapaSupplierOptions({ page_size: 50 })
      .then((res) => {
        setSuppliers(res.items);
        setSupplierLoadError(null);
      })
      .catch(() => {
        setSuppliers([]);
        setSupplierLoadError(t("fields.supplierLoadFailed", "供应商列表加载失败"));
      });
  }, [t]);

  const searchSuppliers = async (q: string) => {
    const seq = ++supplierSearchSeq.current;
    try {
      const res = await listCapaSupplierOptions({
        page_size: 50,
        search: q?.trim() || undefined,
      });
      // Drop stale responses (earlier request finished later).
      if (seq !== supplierSearchSeq.current) return;
      setSuppliers(res.items);
      setSupplierLoadError(null);
    } catch {
      if (seq !== supplierSearchSeq.current) return;
      // Keep existing options; surface error only if list is empty.
      if (suppliers.length === 0) {
        setSupplierLoadError(t("fields.supplierLoadFailed", "供应商列表加载失败"));
      }
    }
  };

  const fetchData = (p: number = page) => {
    setLoading(true);
    const overdue = searchParams.get("overdue") === "true";
    const pendingAction = searchParams.get("pending_action") === "true";
    listCAPAs({
      page: p,
      page_size: 20,
      product_line: productLine || undefined,
      overdue: overdue || undefined,
      pending_action: pendingAction || undefined,
    })
      .then((res) => { setData(res.items); setTotal(res.total); })
      .finally(() => setLoading(false));
  };

  useEffect(() => { fetchData(1); // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [productLine, searchParams]);

  const handleCreate = async (values: CapaCreateForm) => {
    try {
      const payload: Parameters<typeof createCAPA>[0] = {
        title: values.title,
        document_no: values.document_no,
        severity: values.severity,
        due_date: values.due_date?.format("YYYY-MM-DD"),
        product_line_code: productLine || undefined,
        supplier_id: values.supplier_id || null,
        ...(values.track_source ? {
          origin: { kind: "internal_incident", document_no: values.incident_number.trim(),
            evidence_ref: values.incident_reference.trim() },
          part_no: values.part_no.trim(), part_revision: values.part_revision.trim(), lot_no: values.lot_no.trim(),
        } : {}),
      };
      const capa = await createCAPA(payload);
      track("capa_created");
      message.success(tc("messages.operationSuccess", "8D 报告创建成功"));
      setModalOpen(false);
      form.resetFields();
      navigate(`/capa/${capa.report_id}`, { state: { showLessonsLearned: true, problemDescription: values.problem_description } });
    } catch { message.error(tc("messages.operationFailed", "创建失败")); }
  };

  const columns = [
    { title: t("fields.documentNo", "报告编号"), dataIndex: "document_no", key: "document_no", width: 150 },
    { title: t("fields.title", "标题"), dataIndex: "title", key: "title", ellipsis: true },
    {
      title: t("fields.currentStep", "当前步骤"), dataIndex: "status", key: "status", width: 140,
      render: (s: string) => <StatusBadge status={statusVariant(s)}>{statusLabels[s] || s}</StatusBadge>,
    },
    {
      title: t("fields.severity", "严重等级"), dataIndex: "severity", key: "severity", width: 90,
      render: (s: string) => <StatusBadge status={severityVariant(s)}>{s}</StatusBadge>,
    },
    { title: t("fields.dueDate", "期限"), dataIndex: "due_date", key: "due_date", width: 110, render: (v: string | null) => v || "-" },
    {
      title: t("fields.createdAt", "更新时间"), dataIndex: "updated_at", key: "updated_at", width: 170,
      render: (v: string) => formatDateTime(v),
    },
    {
      title: tc("table.operations", "操作"), key: "actions", width: 80,
      render: (_: unknown, record: CAPAReport) => (
        <Button type="link" icon={<FileTextOutlined />} onClick={() => navigate(`/capa/${record.report_id}`)}>
          {t("actions.handle", "处理")}
        </Button>
      ),
    },
  ];

  return (
    <PageShell
      title={t("title", "8D / CAPA")}
      subtitle={t("subtitle", "客诉与质量问题闭环追踪")}
      actions={
        canEdit("capa") ? (
          <Button type="primary" icon={<PlusOutlined />} onClick={() => setModalOpen(true)} data-e2e="capa-create">{t("actions.create", "新建 8D")}</Button>
        ) : undefined
      }
    >
      <DataCard title={t("listTitle", "8D 报告列表")} noPadding>
        <Table className="qf-table" columns={columns} dataSource={data} rowKey="report_id" loading={loading}
          onRow={(record) => ({ 'data-e2e': `row-${record.document_no}` } as any)}
          pagination={{ current: page, total, pageSize: 20, onChange: (p) => { setPage(p); fetchData(p); } }}
        />
      </DataCard>
      <Modal title={t("actions.create", "新建 8D 报告")} open={modalOpen} onOk={() => form.submit()} onCancel={() => setModalOpen(false)}>
        <Form form={form} layout="vertical" onFinish={handleCreate}>
          <Form.Item name="document_no" label={t("fields.documentNo", "报告编号")} rules={[{ required: true }]}>
            <Input placeholder={t("fields.documentNoPlaceholder", "如 8D-2026-001")} />
          </Form.Item>
          <Form.Item name="title" label={t("fields.title", "标题")} rules={[{ required: true }]}>
            <Input placeholder={t("fields.titlePlaceholder", "如 焊接不良客诉")} />
          </Form.Item>
          <Form.Item name="severity" label={t("fields.severity", "严重等级")} initialValue="一般">
            <Select options={[
                    { value: "致命", label: t("severity.fatal") },
                    { value: "严重", label: t("severity.serious") },
                    { value: "一般", label: t("severity.general") },
                    { value: "轻微", label: t("severity.minor") },
                  ]} />
          </Form.Item>
          <Form.Item name="due_date" label={t("fields.dueDate", "完成期限")}>
            <DatePicker style={{ width: "100%" }} />
          </Form.Item>
          <Form.Item
            name="supplier_id"
            label={t("fields.supplier", "关联供应商")}
            extra={supplierLoadError || undefined}
          >
            <Select
              allowClear
              showSearch
              filterOption={false}
              onSearch={searchSuppliers}
              disabled={!!supplierLoadError}
              placeholder={
                supplierLoadError
                  ? supplierLoadError
                  : t("fields.supplierPlaceholder", "请选择供应商")
              }
              options={suppliers.map((s) => ({ value: s.supplier_id, label: `${s.supplier_no} - ${s.name}` }))}
            />
          </Form.Item>
          <Form.Item name="problem_description" label={t("fields.problemDescription", "问题描述（可选）")}>
            <Input.TextArea rows={2} placeholder={t("fields.problemDescriptionPlaceholder", "简述问题现象（可选，用于智能推荐）")} />
          </Form.Item>
          <Form.Item name="track_source" valuePropName="checked">
            <Checkbox>{t("fields.trackSource", "关联内部异常与批次凭证")}</Checkbox>
          </Form.Item>
          <Form.Item noStyle shouldUpdate={(previous, current) => previous.track_source !== current.track_source}>
            {({ getFieldValue }) => getFieldValue("track_source") && (
              <>
                <Form.Item name="incident_number" label={t("fields.incidentNumber", "内部异常编号")}
                  rules={[{ required: true, whitespace: true }]}><Input maxLength={200} /></Form.Item>
                <Form.Item name="incident_reference" label={t("fields.incidentReference", "现场凭据编号或链接")}
                  rules={[{ required: true, whitespace: true }]}><Input maxLength={500} /></Form.Item>
                <Space wrap>
                  <Form.Item name="part_no" label={t("fact.part", "料号")} rules={[{ required: true, whitespace: true }]}>
                    <Input maxLength={100} />
                  </Form.Item>
                  <Form.Item name="part_revision" label={t("fact.revision", "图纸版本")} rules={[{ required: true, whitespace: true }]}>
                    <Input maxLength={80} />
                  </Form.Item>
                  <Form.Item name="lot_no" label={t("fact.lot", "异常批次")} rules={[{ required: true, whitespace: true }]}>
                    <Input maxLength={100} />
                  </Form.Item>
                </Space>
              </>
            )}
          </Form.Item>
        </Form>
      </Modal>
    </PageShell>
  );
}
