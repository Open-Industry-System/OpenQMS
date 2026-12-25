import { useState, useEffect, useCallback, useRef } from "react";
import {
  Table,
  Button,
  Space,
  Input,
  Select,
  App,
  Popconfirm,
  Row,
  Col,
  Statistic,
  Modal,
  Form,
  DatePicker,
  Drawer,
} from "antd";
import {
  PlusOutlined,
  ReloadOutlined,
  EyeOutlined,
  EditOutlined,
  DeleteOutlined,
} from "@ant-design/icons";
import { useTranslation } from "react-i18next";
import { useNavigate, useSearchParams } from "react-router-dom";
import { usePermission } from "../../hooks/usePermission";
import type { Gauge } from "../../types";
import { listGauges, getExpiringGauges, createGauge, deleteGauge } from "../../api/msa";
import dayjs from "dayjs";
import { PageShell, DataCard, StatusBadge } from "../../components/design";

const { Option } = Select;

export default function GaugeListPage() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const { t } = useTranslation("msa");
  const { message } = App.useApp();
  const [deleting, setDeleting] = useState(false);
  const { t: tc } = useTranslation("common");
  const { canEdit } = usePermission();

  const [gauges, setGauges] = useState<Gauge[]>([]);
  const [loading, setLoading] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);

  const [filterSearch, setFilterSearch] = useState("");
  const [filterStatus, setFilterStatus] = useState<string | undefined>();
  const [filterDepartment, setFilterDepartment] = useState<string | undefined>();

  const [expiryDrawerOpen, setExpiryDrawerOpen] = useState(false);
  const [expiryGauges, setExpiryGauges] = useState<Gauge[]>([]);
  const [expiryLoading, setExpiryLoading] = useState(false);

  const [modalOpen, setModalOpen] = useState(false);
  const [modalForm] = Form.useForm();
  const [saving, setSaving] = useState(false);

  const statusLabel = (status: string) => t(`gauge.status.${status}`, { defaultValue: status });
  const statusVariant = (status: string) => {
    switch (status) {
      case "active": return "success";
      case "inactive": return "draft";
      case "calibrating": return "info";
      case "scrapped": return "error";
      default: return "draft";
    }
  };

  const latest = useRef(0);
  const fetchGauges = useCallback(async () => {
    const request = ++latest.current;
    setLoading(true);
    try {
      const params: Record<string, unknown> = { page, page_size: pageSize };
      if (filterSearch.trim()) params.search = filterSearch.trim();
      if (filterStatus) params.status = filterStatus;
      if (filterDepartment) params.department = filterDepartment;
      const resp = await listGauges(params);
      if (request !== latest.current) return;
      setLoadFailed(false);
      setGauges(resp.items);
      setTotal(resp.total);
    } catch {
      if (request !== latest.current) return;
      setLoadFailed(true);
      setGauges([]);
      setTotal(0);
    } finally {
      if (request === latest.current) setLoading(false);
    }
  }, [page, pageSize, filterSearch, filterStatus, filterDepartment]);

  const search = () => {
    if (page !== 1) setPage(1);
    else if (!loading) void fetchGauges();
  };

  useEffect(() => {
    fetchGauges();
  }, [fetchGauges]);

  const handleOpenExpiryDrawer = async () => {
    setExpiryDrawerOpen(true);
    setExpiryLoading(true);
    try {
      const resp = await getExpiringGauges(30);
      setExpiryGauges(resp.items);
    } catch {
      message.error(t("gauge.expiryLoadFailed"));
    } finally {
      setExpiryLoading(false);
    }
  };

  // 仪表盘「MSA 量具到期」下钻：自动打开到期抽屉
  useEffect(() => {
    if (searchParams.get("expiring") === "30d") {
      handleOpenExpiryDrawer();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const handleDelete = async (id: string) => {
    if (deleting) return;
    setDeleting(true);
    try {
      await deleteGauge(id);
      message.success(t("gauge.deleteSuccess"));
      await fetchGauges();
    } catch (e: unknown) {
      const err = e as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || t("gauge.deleteFailed"));
    } finally {
      setDeleting(false);
    }
  };

  const handleCreate = async () => {
    try {
      const values = await modalForm.validateFields();
      setSaving(true);
      await createGauge({
        ...values,
        next_calibration_date: values.next_calibration_date
          ? values.next_calibration_date.format("YYYY-MM-DD")
          : null,
      });
      message.success(t("gauge.createSuccess"));
      setModalOpen(false);
      modalForm.resetFields();
      fetchGauges();
    } catch (err: unknown) {
      if (err && typeof err === "object" && "errorFields" in err) return;
      message.error(t("gauge.createFailed"));
    } finally {
      setSaving(false);
    }
  };

  const activeCount = gauges.filter((g) => g.status === "active").length;
  const expiringCount = gauges.filter((g) => {
    if (!g.next_calibration_date) return false;
    const days = dayjs(g.next_calibration_date).diff(dayjs(), "day");
    return days <= 30 && days >= 0;
  }).length;

  const columns = [
    {
      title: t("gauge.columns.gaugeNo"),
      dataIndex: "gauge_no",
      width: 160,
      render: (no: string) => <span className="qf-mono">{no}</span>,
    },
    { title: t("gauge.columns.name"), dataIndex: "name", width: 180 },
    { title: t("gauge.columns.model"), dataIndex: "model", render: (v: string | null) => v || "—" },
    { title: t("gauge.columns.department"), dataIndex: "department", width: 120, render: (v: string | null) => v || "—" },
    {
      title: t("gauge.columns.status"),
      dataIndex: "status",
      width: 100,
      render: (status: string) => {
        return <StatusBadge status={statusVariant(status)}>{statusLabel(status)}</StatusBadge>;
      },
    },
    {
      title: t("gauge.columns.nextCalibration"),
      dataIndex: "next_calibration_date",
      width: 140,
      render: (v: string | null) => {
        if (!v) return "—";
        const days = dayjs(v).diff(dayjs(), "day");
        const isExpiringSoon = days <= 30;
        return (
          <span style={isExpiringSoon ? { color: "var(--qf-red)", fontWeight: 500 } : {}}>
            {dayjs(v).format("YYYY-MM-DD")}
            {isExpiringSoon && days >= 0 && <span style={{ marginLeft: 4, fontSize: 12 }}>({days}{t("gauge.columns.days", { days })})</span>}
            {days < 0 && <span style={{ marginLeft: 4, fontSize: 12, color: "var(--qf-red)" }}>({t("gauge.expired")})</span>}
          </span>
        );
      },
    },
    {
      title: tc("table.operations"),
      width: 200,
      render: (_: unknown, record: Gauge) => (
        <Space size="small">
          <Button
            size="small"
            icon={<EyeOutlined />}
            onClick={() => navigate(`/msa/gauges/${record.gauge_id}`)}
          >
            {tc("actions.view")}
          </Button>
          {canEdit('msa') && (
            <>
              <Button
                size="small"
                icon={<EditOutlined />}
                onClick={() => navigate(`/msa/gauges/${record.gauge_id}?edit=1`)}
              >
                {tc("actions.edit")}
              </Button>
              <Popconfirm
                title={t("gauge.confirmDelete", { number: record.gauge_no, name: record.name })}
                okText={tc("actions.delete")}
                okButtonProps={{ danger: true, loading: deleting }}
                cancelButtonProps={{ disabled: deleting }}
                onConfirm={() => handleDelete(record.gauge_id)}
              >
                <Button size="small" danger disabled={deleting} icon={<DeleteOutlined />}>
                  {tc("actions.delete")}
                </Button>
              </Popconfirm>
            </>
          )}
        </Space>
      ),
    },
  ];

  return (
    <PageShell title={t("gauge.title")} subtitle={t("title")}>
      <Row gutter={[16, 16]} style={{ marginBottom: 24 }}>
        <Col xs={12} lg={6}>
          <DataCard title={t("gauge.total")} noPadding>
            <Statistic
              value={total}
              valueStyle={{ fontFamily: "var(--qf-font-mono)", color: "var(--qf-text-primary)" }}
            />
          </DataCard>
        </Col>
        <Col xs={12} lg={6}>
          <DataCard title={t("gauge.active")} noPadding>
            <Statistic
              value={activeCount}
              valueStyle={{ fontFamily: "var(--qf-font-mono)", color: "var(--qf-green)" }}
            />
          </DataCard>
        </Col>
        <Col xs={12} lg={6}>
          <DataCard title={t("gauge.inactiveOrOther")} noPadding>
            <Statistic
              value={total - activeCount}
              valueStyle={{ fontFamily: "var(--qf-font-mono)", color: "var(--qf-text-secondary)" }}
            />
          </DataCard>
        </Col>
        <Col xs={12} lg={6}>
          <DataCard
            title={t("gauge.expiring30Days")}
            noPadding
            elevated={expiringCount > 0}
            style={{ cursor: "pointer" }}
            onClick={handleOpenExpiryDrawer}
          >
            <Statistic
              value={expiringCount}
              valueStyle={{ fontFamily: "var(--qf-font-mono)", color: expiringCount > 0 ? "var(--qf-red)" : "var(--qf-text-primary)" }}
            />
          </DataCard>
        </Col>
      </Row>

      <DataCard
        title={t("gauge.title")}
        extra={
          <Space>
            {canEdit('msa') && (
              <Button type="primary" icon={<PlusOutlined />} onClick={() => setModalOpen(true)}>
                {t("gauge.new")}
              </Button>
            )}
            <Button icon={<ReloadOutlined />} disabled={loading} onClick={fetchGauges}>
              {tc("actions.refresh")}
            </Button>
          </Space>
        }
      >
        <Space style={{ marginBottom: 16 }} wrap>
          <Input
            placeholder={t("gauge.searchPlaceholder")}
            allowClear
            style={{ width: 220 }}
            value={filterSearch}
            onChange={(e) => { setFilterSearch(e.target.value); setPage(1); }}
            onPressEnter={search}
          />
          <Select
            placeholder={t("gauge.columns.status")}
            allowClear
            style={{ width: 140 }}
            value={filterStatus}
            onChange={(v) => {
              setFilterStatus(v || undefined);
              setPage(1);
            }}
          >
            <Option value="active">{t("gauge.status.active")}</Option>
            <Option value="inactive">{t("gauge.status.inactive")}</Option>
            <Option value="calibrating">{t("gauge.status.calibrating")}</Option>
            <Option value="scrapped">{t("gauge.status.scrapped")}</Option>
          </Select>
          <Select
            placeholder={t("gauge.columns.department")}
            allowClear
            style={{ width: 140 }}
            value={filterDepartment}
            onChange={(v) => {
              setFilterDepartment(v || undefined);
              setPage(1);
            }}
          >
            <Option value="IQC">{t("gauge.department.IQC")}</Option>
            <Option value="PQC">{t("gauge.department.PQC")}</Option>
            <Option value="OQC">{t("gauge.department.OQC")}</Option>
            <Option value="实验室">{t("gauge.department.labValue")}</Option>
          </Select>
          <Button type="primary" loading={loading} onClick={search}>
            {tc("actions.search")}
          </Button>
        </Space>

        <Table
          className="qf-table"
          rowKey="gauge_id"
          columns={columns}
          dataSource={gauges}
          locale={loadFailed ? { emptyText: <span role="alert">{t("gauge.listLoadFailed")}</span> } : undefined}
          loading={loading}
          pagination={{
            current: page,
            pageSize: pageSize,
            total: total,
            showSizeChanger: true,
            onChange: (p, ps) => {
              setPage(p);
              setPageSize(ps || 20);
            },
          }}
        />
      </DataCard>

      <Drawer
        title={t("gauge.expiryDrawerTitle")}
        open={expiryDrawerOpen}
        onClose={() => setExpiryDrawerOpen(false)}
        width={640}
      >
        <Table
          className="qf-table"
          rowKey="gauge_id"
          dataSource={expiryGauges}
          loading={expiryLoading}
          pagination={false}
          columns={[
            { title: t("gauge.columns.gaugeNo"), dataIndex: "gauge_no", width: 140, render: (v: string) => <span className="qf-mono">{v}</span> },
            { title: t("gauge.columns.name"), dataIndex: "name" },
            {
              title: t("gauge.columns.expiryDate"),
              dataIndex: "next_calibration_date",
              render: (v: string) => dayjs(v).format("YYYY-MM-DD"),
            },
            {
              title: t("gauge.columns.remainingDays"),
              render: (_: unknown, record: Gauge) => {
                const days = dayjs(record.next_calibration_date).diff(dayjs(), "day");
                return (
                  <span style={{ color: days <= 7 ? "var(--qf-red)" : undefined, fontWeight: days <= 7 ? 600 : undefined }}>
                    {days}{t("gauge.columns.days", { days })}
                  </span>
                );
              },
            },
          ]}
        />
      </Drawer>

      <Modal
        title={t("gauge.new")}
        open={modalOpen}
        onCancel={() => {
          setModalOpen(false);
          modalForm.resetFields();
        }}
        onOk={handleCreate}
        confirmLoading={saving}
        okText={tc("actions.save")}
        cancelText={tc("actions.cancel")}
        destroyOnHidden
        okButtonProps={{ className: "qf-btn-primary" }}
      >
        <Form form={modalForm} layout="vertical">
          <Form.Item label={t("gauge.fields.gauge_no")} name="gauge_no" rules={[{ required: true, message: tc("messages.confirmOperation") }]}>
            <Input />
          </Form.Item>
          <Form.Item label={t("gauge.fields.name")} name="name" rules={[{ required: true, message: tc("messages.confirmOperation") }]}>
            <Input />
          </Form.Item>
          <Form.Item label={t("gauge.fields.model")} name="model">
            <Input />
          </Form.Item>
          <Form.Item label={t("gauge.fields.manufacturer")} name="manufacturer">
            <Input />
          </Form.Item>
          <Form.Item label={t("gauge.fields.resolution")} name="resolution">
            <Input type="number" />
          </Form.Item>
          <Form.Item label={t("gauge.fields.measuring_range")} name="measuring_range">
            <Input placeholder={t("gauge.placeholders.measuring_range", { defaultValue: "如: 0-150mm" })} />
          </Form.Item>
          <Form.Item label={t("gauge.fields.department")} name="department">
            <Select allowClear placeholder={t("gauge.placeholders.selectDepartment", { defaultValue: "选择部门" })}>
              <Option value="IQC">{t("gauge.department.IQC")}</Option>
              <Option value="PQC">{t("gauge.department.PQC")}</Option>
              <Option value="OQC">{t("gauge.department.OQC")}</Option>
              <Option value="实验室">{t("gauge.department.labValue")}</Option>
            </Select>
          </Form.Item>
          <Form.Item label={t("gauge.fields.location")} name="location">
            <Input />
          </Form.Item>
          <Form.Item label={t("gauge.fields.calibration_cycle_days")} name="calibration_cycle_days">
            <Input type="number" />
          </Form.Item>
          <Form.Item label={t("gauge.fields.next_calibration_date")} name="next_calibration_date">
            <DatePicker style={{ width: "100%" }} />
          </Form.Item>
        </Form>
      </Modal>
    </PageShell>
  );
}
