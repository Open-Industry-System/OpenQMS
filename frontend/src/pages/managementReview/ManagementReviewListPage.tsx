import { useState, useEffect } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { Table, Button, Space, Select, Modal, Form, Input, DatePicker, message } from "antd";
import { PlusOutlined } from "@ant-design/icons";
import { useTranslation } from "react-i18next";
import { usePermission } from "../../hooks/usePermission";
import { useProductLineStore } from "../../store/productLineStore";
import { createManagementReview, listEligibleReviewPeople, listManagementReviews } from "../../api/managementReview";
import type { ManagementReview } from "../../types";
import PageShell from "../../components/design/PageShell";
import DataCard from "../../components/design/DataCard";
import StatusBadge from "../../components/design/StatusBadge";
import { useReviewStatusMap, useReviewStatusColor } from "./useOptions";

export default function ManagementReviewListPage() {
  const { t } = useTranslation("managementReview");
  const { t: tc } = useTranslation("common");
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { canEdit } = usePermission();
  const { selected: selectedPL, productLines } = useProductLineStore();
  const statusMap = useReviewStatusMap();
  const statusColor = useReviewStatusColor();

  const [data, setData] = useState<ManagementReview[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [page, setPage] = useState(Number(searchParams.get("page")) || 1);
  const [statusFilter, setStatusFilter] = useState(searchParams.get("status") || undefined);
  const [createOpen, setCreateOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const [form] = Form.useForm();
  const [people, setPeople] = useState<{ user_id: string; username: string; display_name: string | null }[]>([]);
  const createLine = Form.useWatch("product_line_code", form);

  const fetchData = async () => {
    setLoading(true);
    try {
      const res = await listManagementReviews({
        page,
        page_size: 20,
        status: statusFilter,
        product_line_code: selectedPL || undefined,
      });
      setData(res.items);
      setTotal(res.total);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    const params = new URLSearchParams();
    if (page > 1) params.set("page", String(page));
    if (statusFilter) params.set("status", statusFilter);
    setSearchParams(params, { replace: true });
    fetchData();
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [page, statusFilter, selectedPL]);

  useEffect(() => {
    if (!createOpen) return;
    let current = true;
    listEligibleReviewPeople(createLine || undefined).then(values => {
      if (current) setPeople(values);
    }).catch(() => { if (current) setPeople([]); });
    return () => { current = false; };
  }, [createOpen, createLine]);

  const startCreate = () => {
    form.resetFields();
    form.setFieldValue("product_line_code", selectedPL || undefined);
    setCreateOpen(true);
  };

  const submitReview = async () => {
    const values = await form.validateFields();
    setSaving(true);
    try {
      const created = await createManagementReview({
        title: values.title, location: values.location, product_line_code: values.product_line_code,
        review_date: values.review_date.format("YYYY-MM-DD"),
        period_start: values.period_start.format("YYYY-MM-DD"), period_end: values.period_end.format("YYYY-MM-DD"),
        as_of: values.as_of.format(), chair_person_id: values.chair_person_id,
        participants: (values.participants || []).map((userId: string) => {
          const person = people.find(entry => entry.user_id === userId);
          return { user_id: userId, name: person?.display_name || person?.username || "", role: "", department: "" };
        }),
      });
      setCreateOpen(false);
      navigate(`/management-reviews/${created.review_id}`);
    } catch (error) {
      const detail = (error as { response?: { data?: { detail?: unknown } } }).response?.data?.detail;
      message.error(typeof detail === "string" ? detail : "保存管理评审计划失败");
    } finally {
      setSaving(false);
    }
  };

  const columns = [
    { title: t("table.docNo", "编号"), dataIndex: "doc_no", key: "doc_no", width: 140 },
    { title: t("table.title", "主题"), dataIndex: "title", key: "title" },
    { title: t("table.reviewDate", "评审日期"), dataIndex: "review_date", key: "review_date", width: 120 },
    {
      title: t("table.status", "状态"), dataIndex: "status", key: "status", width: 120,
      render: (s: string) => {
        return <StatusBadge status={statusColor[s] || "info"}>{statusMap[s] || s}</StatusBadge>;
      },
    },
    {
      title: t("table.productLine", "产品线"), dataIndex: "product_line_code", key: "product_line_code", width: 120,
      render: (v: string | null) => v || t("descriptions.allPlants", "全厂"),
    },
    {
      title: tc("table.operations", "操作"), key: "action", width: 80,
      render: (_: unknown, record: ManagementReview) => (
        <Button type="link" onClick={() => navigate(`/management-reviews/${record.review_id}`)}>{tc("actions.view", "查看")}</Button>
      ),
    },
  ];

  return (
    <PageShell
      title={t("pageTitle.list", "管理评审")}
      subtitle={t("pageSubtitle.list", "管理层质量评审计划")}
      actions={
        canEdit('management_review') && (
          <Button type="primary" icon={<PlusOutlined />} onClick={startCreate}>{t("actions.newReview", "新建评审")}</Button>
        )
      }
    >
      <DataCard title={t("card.reviewList", "评审清单")}>
        <Space wrap style={{ marginBottom: 16 }}>
          <Select
            allowClear placeholder={t("filter.statusPlaceholder", "状态筛选")} style={{ width: 150 }}
            value={statusFilter}
            onChange={(v) => { setStatusFilter(v); setPage(1); }}
          >
            {Object.entries(statusMap).map(([k, v]) => (
              <Select.Option key={k} value={k}>{v}</Select.Option>
            ))}
          </Select>
        </Space>
        <Table
          className="qf-table"
          rowKey="review_id" columns={columns} dataSource={data} loading={loading}
          pagination={{ total, current: page, pageSize: 20, onChange: setPage }}
        />
      </DataCard>
      <Modal title="新建评审" open={createOpen} onCancel={() => setCreateOpen(false)}
        onOk={submitReview} confirmLoading={saving}>
        <Form form={form} layout="vertical">
          <Form.Item name="title" label="评审主题" rules={[{ required: true, whitespace: true }]}><Input /></Form.Item>
          <Form.Item name="product_line_code" label="产品线范围">
            <Select allowClear placeholder="未选择时使用当前授权厂线" options={productLines.map(line => ({ value: line.code, label: line.name }))}
              onChange={() => form.setFieldsValue({ chair_person_id: undefined, participants: [] })} />
          </Form.Item>
          <Space wrap>
            <Form.Item name="period_start" label="期间起始" rules={[{ required: true }]}><DatePicker /></Form.Item>
            <Form.Item name="period_end" label="期间结束" rules={[{ required: true }]}><DatePicker /></Form.Item>
          </Space>
          <Space wrap>
            <Form.Item name="as_of" label="数据截止时间" rules={[{ required: true }]}><DatePicker showTime /></Form.Item>
            <Form.Item name="review_date" label="评审日期" rules={[{ required: true }]}><DatePicker /></Form.Item>
          </Space>
          <Form.Item name="chair_person_id" label="主持人" rules={[{ required: true }]}>
            <Select options={people.map(person => ({ value: person.user_id, label: person.display_name || person.username }))} />
          </Form.Item>
          <Form.Item name="participants" label="参与人">
            <Select mode="multiple" options={people.map(person => ({ value: person.user_id, label: person.display_name || person.username }))} />
          </Form.Item>
          <Form.Item name="location" label="评审地点"><Input /></Form.Item>
        </Form>
      </Modal>
    </PageShell>
  );
}
