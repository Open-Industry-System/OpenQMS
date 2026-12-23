import { useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { formatDateTime } from "../../utils/dateTime";
import {
  Table, Button, Modal, Form, Input, InputNumber, Select, Switch,
  Popconfirm, App, Row, Col, Statistic, Space, Alert,
} from "antd";
import {
  PlusOutlined, FileTextOutlined, DeleteOutlined,
  AreaChartOutlined, AlertOutlined, BarChartOutlined,
} from "@ant-design/icons";
import {
  listInspectionCharacteristics,
  createInspectionCharacteristic,
  deleteInspectionCharacteristic,
  listSPCMeasurementSources,
} from "../../api/spc";
import type { InspectionCharacteristic } from "../../types";
import type { CreateICRequest, SPCMeasurementSource } from "../../types/spc";
import { useAuthStore } from "../../store/authStore";
import { usePermission } from "../../hooks/usePermission";
import { useProductLineStore } from "../../store/productLineStore";
import { PageShell, DataCard, StatusBadge } from "../../components/design";

type ChartForm = CreateICRequest & { usesCriterion?: boolean; planSource?: string };
const capabilityIndices = ["cp", "cpk", "cpu", "cpl", "pp", "ppk", "ppu", "ppl"] as const;

export default function SPCListPage() {
  const { t } = useTranslation("spc");
  const { t: tc } = useTranslation("common");
  const { t: tv } = useTranslation("validation");
  const { message } = App.useApp();
  const [data, setData] = useState<InspectionCharacteristic[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [page, setPage] = useState(1);
  const [modalOpen, setModalOpen] = useState(false);
  const [searchProcess, setSearchProcess] = useState("");
  const [measurementSources, setMeasurementSources] = useState<SPCMeasurementSource[]>([]);
  const [form] = Form.useForm<ChartForm>();
  const createChartType = Form.useWatch("chart_type", form) ?? "xbar_r";
  const usesCriterion = Form.useWatch("usesCriterion", form);
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  // 仪表盘「SPC 异常」下钻
  const filterAbnormal = searchParams.get("abnormal") === "true";

  const _user = useAuthStore((s) => s.user);
  const { canEdit, canView } = usePermission();
  const productLine = useProductLineStore((s) => s.selected);

  const chartTypeLabel = (type: string) => t(`chartType.${type}`, { defaultValue: type });

  const fetchData = (p: number = page) => {
    setLoading(true);
    listInspectionCharacteristics({
      page: p,
      page_size: 20,
      product_line: productLine || undefined,
      process_name: searchProcess || undefined,
      abnormal: filterAbnormal || undefined,
    })
      .then((res) => {
        setData(res.items);
        setTotal(res.total);
      })
      .finally(() => setLoading(false));
  };

  useEffect(() => {
    fetchData(1);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [productLine, searchParams]);

  useEffect(() => {
    if (!modalOpen || !productLine || !canView("planning")) return;
    let active = true;
    setMeasurementSources([]);
    listSPCMeasurementSources(productLine).then((sources) => { if (active) setMeasurementSources(sources); })
      .catch(() => { if (active) message.error(t("workflow.loadFailed")); });
    return () => { active = false; };
  }, [modalOpen, productLine, canView, message, t]);

  const chartSource = (key?: string) => measurementSources.find((source) => source.control_plan_item_id === key);

  const handleCreate = async ({ usesCriterion, capability_criterion, planSource, ...values }: ChartForm) => {
    if (values.spec_lower == null && values.spec_upper == null) {
      message.warning(t("workflow.specificationRequired"));
      return;
    }
    if (values.spec_lower != null && values.spec_upper != null && values.spec_lower >= values.spec_upper) {
      message.warning(t("workflow.specificationOrder"));
      return;
    }
    const method = ["p", "np"].includes(values.chart_type) ? "batch_conformance" : "capability_index";
    const source = chartSource(planSource);
    if (planSource && !source) {
      message.warning(t("workflow.controlPlanSourceUnavailable"));
      return;
    }
    try {
      const ic = await createInspectionCharacteristic({
        ...values,
        product_line: productLine || undefined,
        subgroup_size: values.chart_type === "xbar_r" ? values.subgroup_size ?? 5 : 1,
        unit: values.unit?.trim() || undefined,
        product_no: values.product_no?.trim() || undefined,
        control_plan_version_id: source?.control_plan_version_id,
        control_plan_item_id: source?.control_plan_item_id,
        capability_criterion: usesCriterion && capability_criterion && !["c", "u"].includes(values.chart_type)
          ? { ...capability_criterion, method }
          : undefined,
      });
      message.success(t("list.createSuccess"));
      setModalOpen(false);
      form.resetFields();
      navigate(`/spc/${ic.ic_id}`);
    } catch {
      message.error(t("list.createFailed"));
    }
  };

  const handleDelete = async (id: string) => {
    try {
      await deleteInspectionCharacteristic(id);
      message.success(t("list.deleteSuccess"));
      fetchData();
    } catch {
      message.error(t("list.deleteFailed"));
    }
  };

  const totalCount = data.length;
  const lockedCount = data.filter((d) => d.control_limits_locked).length;

  const columns = [
    {
      title: t("list.columns.characteristic_name"),
      dataIndex: "characteristic_name",
      key: "characteristic_name",
      ellipsis: true,
    },
    {
      title: t("list.columns.process_name"),
      dataIndex: "process_name",
      key: "process_name",
      width: 140,
    },
    {
      title: t("list.columns.chart_type"),
      dataIndex: "chart_type",
      key: "chart_type",
      width: 120,
      render: (t: string) => chartTypeLabel(t),
    },
    {
      title: t("list.columns.spec_upper"),
      dataIndex: "spec_upper",
      key: "spec_upper",
      width: 100,
      render: (v: number) => <span className="qf-mono">{v}</span>,
    },
    {
      title: t("list.columns.spec_lower"),
      dataIndex: "spec_lower",
      key: "spec_lower",
      width: 100,
      render: (v: number) => <span className="qf-mono">{v}</span>,
    },
    {
      title: t("list.columns.control_limits_locked"),
      dataIndex: "control_limits_locked",
      key: "control_limits_locked",
      width: 120,
      render: (locked: boolean) => (
        <StatusBadge status={locked ? "approved" : "warning"}>
          {locked ? t("list.limitStatus.locked") : t("list.limitStatus.auto")}
        </StatusBadge>
      ),
    },
    {
      title: t("list.columns.updated_at"),
      dataIndex: "updated_at",
      key: "updated_at",
      width: 170,
      render: (v: string) => formatDateTime(v),
    },
    {
      title: tc("table.operations"),
      key: "actions",
      width: 160,
      render: (_: unknown, record: InspectionCharacteristic) => (
        <>
          <Button
            type="link"
            icon={<FileTextOutlined />}
            onClick={() => navigate(`/spc/${record.ic_id}`)}
          >
            {t("list.view")}
          </Button>
          {canEdit('spc') && (
            <Popconfirm title={t("list.confirmDelete")} onConfirm={() => handleDelete(record.ic_id)}>
              <Button type="link" danger icon={<DeleteOutlined />}>
                {tc("actions.delete")}
              </Button>
            </Popconfirm>
          )}
        </>
      ),
    },
  ];

  const actions = canEdit('spc') ? (
    <Button type="primary" icon={<PlusOutlined />} onClick={() => setModalOpen(true)}>
      {t("list.newCharacteristic")}
    </Button>
  ) : null;

  return (
    <PageShell title={t("list.title")} subtitle={t("list.title")} actions={actions}>
      {/* KPI Cards */}
      <Row gutter={[16, 16]} style={{ marginBottom: 24 }}>
        <Col xs={12} lg={6}>
          <DataCard title={t("list.totalCharacteristics")} noPadding>
            <Statistic
              value={totalCount}
              prefix={<AreaChartOutlined style={{ color: "var(--qf-cyan)" }} />}
              valueStyle={{ fontFamily: "var(--qf-font-mono)", color: "var(--qf-text-primary)" }}
            />
          </DataCard>
        </Col>
        <Col xs={12} lg={6}>
          <DataCard title={t("list.lockedLimits")} noPadding>
            <Statistic
              value={lockedCount}
              prefix={<BarChartOutlined style={{ color: "var(--qf-green)" }} />}
              valueStyle={{ fontFamily: "var(--qf-font-mono)", color: "var(--qf-green)" }}
            />
          </DataCard>
        </Col>
        <Col xs={12} lg={6}>
          <DataCard title={t("list.unlockedLimits")} noPadding>
            <Statistic
              value={totalCount - lockedCount}
              prefix={<AlertOutlined style={{ color: "var(--qf-amber)" }} />}
              valueStyle={{ fontFamily: "var(--qf-font-mono)", color: "var(--qf-amber)" }}
            />
          </DataCard>
        </Col>
        <Col xs={12} lg={6}>
          <DataCard title={t("list.newBatchesThisWeek")} noPadding>
            <Statistic
              value="-"
              prefix={<BarChartOutlined style={{ color: "var(--qf-text-tertiary)" }} />}
              valueStyle={{ fontFamily: "var(--qf-font-mono)", color: "var(--qf-text-tertiary)" }}
            />
          </DataCard>
        </Col>
      </Row>

      <Space wrap style={{ marginBottom: 16 }}>
        <Input.Search
          placeholder={t("list.searchPlaceholder")}
          allowClear
          onSearch={(v) => {
            setSearchProcess(v);
            setPage(1);
            fetchData(1);
          }}
          style={{ width: 240 }}
        />
      </Space>

      <Table
        className="qf-table"
        columns={columns}
        dataSource={data}
        rowKey="ic_id"
        loading={loading}
        pagination={{
          current: page,
          total,
          pageSize: 20,
          onChange: (p) => {
            setPage(p);
            fetchData(p);
          },
        }}
      />

      <Modal
        title={t("list.newCharacteristic")}
        open={modalOpen}
        onOk={() => form.submit()}
        onCancel={() => setModalOpen(false)}
        width={560}
        okButtonProps={{ className: "qf-btn-primary" }}
      >
        <Form form={form} layout="vertical" onFinish={handleCreate}>
          {canView("planning") && productLine && (
            <Form.Item name="planSource" label={t("workflow.controlPlanSource")}>
              <Select allowClear showSearch optionFilterProp="label"
                options={measurementSources.map((source) => ({ value: source.control_plan_item_id,
                  label: `${source.document_no} V${source.version} · ${source.process_name} · ${source.characteristic_name}` }))}
                onChange={(key) => {
                  const source = chartSource(key);
                  if (source) form.setFieldsValue({ process_name: source.process_name,
                    characteristic_name: source.characteristic_name, unit: source.unit ?? undefined });
                }} />
            </Form.Item>
          )}
          <Form.Item
            name="process_name"
            label={t("list.form.process_name")}
            rules={[{ required: true, message: tv("required", { field: t("list.form.process_name") }) }]}
          >
            <Input placeholder={t("list.form.processPlaceholder")} />
          </Form.Item>
          <Form.Item
            name="characteristic_name"
            label={t("list.form.characteristic_name")}
            rules={[{ required: true, message: tv("required", { field: t("list.form.characteristic_name") }) }]}
          >
            <Input placeholder={t("list.form.characteristicPlaceholder")} />
          </Form.Item>
          <Form.Item
            name="chart_type"
            label={t("list.form.chart_type")}
            initialValue="xbar_r"
            rules={[{ required: true }]}
          >
            <Select>
              <Select.Option value="xbar_r">{chartTypeLabel("xbar_r")}</Select.Option>
              <Select.Option value="imr">{chartTypeLabel("imr")}</Select.Option>
              <Select.Option value="p">{chartTypeLabel("p")}</Select.Option>
              <Select.Option value="np">{chartTypeLabel("np")}</Select.Option>
              <Select.Option value="c">{chartTypeLabel("c")}</Select.Option>
              <Select.Option value="u">{chartTypeLabel("u")}</Select.Option>
            </Select>
          </Form.Item>
          {createChartType === "xbar_r" && (
            <Form.Item name="subgroup_size" label={t("list.form.subgroup_size")} initialValue={5}>
              <InputNumber min={2} max={10} precision={0} />
            </Form.Item>
          )}
          {["np", "c"].includes(createChartType) && (
            <Form.Item>
              <Alert type="info" showIcon message={t("list.form.fixedSampleAlert")} />
            </Form.Item>
          )}
          <Row gutter={16}>
            <Col xs={24} lg={8}>
              <Form.Item
                name="spec_lower"
                label={t("list.form.spec_lower")}
              >
                <InputNumber step={0.01} />
              </Form.Item>
            </Col>
            <Col xs={24} lg={8}>
              <Form.Item
                name="spec_upper"
                label={t("list.form.spec_upper")}
              >
                <InputNumber step={0.01} />
              </Form.Item>
            </Col>
            <Col xs={24} lg={8}>
              <Form.Item
                name="target_value"
                label={t("list.form.target_value")}
              >
                <InputNumber step={0.01} />
              </Form.Item>
            </Col>
          </Row>
          <Row gutter={16}>
            <Col xs={24} lg={12}><Form.Item name="unit" label={t("workflow.unit")}><Input maxLength={32} /></Form.Item></Col>
            <Col xs={24} lg={12}><Form.Item name="product_no" label={t("workflow.productNumber")}><Input maxLength={100} /></Form.Item></Col>
          </Row>
          {!["c", "u"].includes(createChartType) && (
            <>
              <Form.Item name="usesCriterion" label={t("workflow.addCriterion")} valuePropName="checked"><Switch /></Form.Item>
              {usesCriterion && (
                <>
                  <Form.Item name={["capability_criterion", "version"]} label={t("workflow.criterionVersion")} rules={[{ required: true, whitespace: true }]}>
                    <Input maxLength={100} />
                  </Form.Item>
                  {!["p", "np"].includes(createChartType) && (
                    <Row gutter={16}>
                      <Col xs={24} lg={12}><Form.Item name={["capability_criterion", "index"]} label={t("workflow.criterionIndex")} rules={[{ required: true }]}>
                        <Select options={capabilityIndices.map((index) => ({ value: index, label: index.toUpperCase() }))} />
                      </Form.Item></Col>
                      <Col xs={24} lg={12}><Form.Item name={["capability_criterion", "threshold"]} label={t("workflow.criterionThreshold")} rules={[{ required: true, type: "number", min: 0.001 }]}>
                        <InputNumber min={0.001} step={0.01} />
                      </Form.Item></Col>
                    </Row>
                  )}
                  <Form.Item name={["capability_criterion", "minimum_sample_count"]} label={t("workflow.minimumSamples")} rules={[{ required: true, type: "number", min: 2 }]}>
                    <InputNumber min={2} precision={0} />
                  </Form.Item>
                </>
              )}
            </>
          )}
        </Form>
      </Modal>
    </PageShell>
  );
}
