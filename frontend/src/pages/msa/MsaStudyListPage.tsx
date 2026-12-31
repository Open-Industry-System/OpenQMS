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
} from "antd";
import {
  PlusOutlined,
  ReloadOutlined,
  EyeOutlined,
  DeleteOutlined,
} from "@ant-design/icons";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router-dom";
import { useAuthStore } from "../../store/authStore";
import { usePermission } from "../../hooks/usePermission";
import type { MsaStudyOverview } from "../../types";
import { listMsaStudies, deleteGrrStudy, deleteBiasStudy, deleteLinearityStudy, deleteStabilityStudy, deleteAttributeStudy } from "../../api/msa";
import dayjs from "dayjs";
import { PageShell, DataCard, StatusBadge } from "../../components/design";

const { Option } = Select;

// Backend stores Chinese study type values; this map links them to English keys and routes.
const MSA_TYPE_KEY: Record<string, string> = {
  "GRR": "grr",
  "偏倚": "bias",
  "线性": "linearity",
  "稳定性": "stability",
  "计数型": "attribute",
};

export default function MsaStudyListPage() {
  const navigate = useNavigate();
  const { t } = useTranslation("msa");
  const { message } = App.useApp();
  const [deleting, setDeleting] = useState(false);
  const { t: tc } = useTranslation("common");
  const _user = useAuthStore((s) => s.user);
  const { canCreate, canEdit } = usePermission();

  const [studies, setStudies] = useState<MsaStudyOverview[]>([]);
  const [loading, setLoading] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);

  const [filterSearch, setFilterSearch] = useState("");
  const [filterType, setFilterType] = useState<string | undefined>();
  const [filterStatus, setFilterStatus] = useState<string | undefined>();

  const [createModalOpen, setCreateModalOpen] = useState(false);
  const [createForm] = Form.useForm();
  const [_creating, _setCreating] = useState(false);

  const statusLabel = (status: string) => t(`study.status.${status}`, { defaultValue: status });
  const statusVariant = (status: string): string => {
    switch (status) {
      case "completed": return "success";
      case "ongoing": return "warning";
      case "draft": return "info";
      default: return "info";
    }
  };
  const typeLabel = (type: string) => t(`study.type.${type}`, { defaultValue: type });
  const typeVariant = (type: string): string => {
    const key = MSA_TYPE_KEY[type] || type;
    const variantMap: Record<string, string> = {
      grr: "info", bias: "normal", linearity: "warning", stability: "rework", attribute: "success",
    };
    return variantMap[key] || "draft";
  };

  const latest = useRef(0);
  const fetchStudies = useCallback(async () => {
    const request = ++latest.current;
    setLoading(true);
    try {
      const params: Record<string, unknown> = { page, page_size: pageSize };
      if (filterType) params.type = MSA_TYPE_KEY[filterType];
      if (filterStatus) params.status = filterStatus;
      if (filterSearch.trim()) params.search = filterSearch.trim();
      const resp = await listMsaStudies(params);
      if (request !== latest.current) return;
      setLoadFailed(false);
      setStudies(resp.items);
      setTotal(resp.total);
    } catch {
      if (request !== latest.current) return;
      setLoadFailed(true);
      setStudies([]);
      setTotal(0);
    } finally {
      if (request === latest.current) setLoading(false);
    }
  }, [page, pageSize, filterSearch, filterType, filterStatus]);

  const search = () => {
    if (page !== 1) setPage(1);
    else if (!loading) void fetchStudies();
  };

  useEffect(() => {
    fetchStudies();
  }, [fetchStudies]);

  const handleDelete = async (record: MsaStudyOverview) => {
    if (deleting) return;
    setDeleting(true);
    try {
      const typeMap: Record<string, (id: string) => Promise<void>> = {
        GRR: deleteGrrStudy,
        偏倚: deleteBiasStudy,
        线性: deleteLinearityStudy,
        稳定性: deleteStabilityStudy,
        计数型: deleteAttributeStudy,
      };
      const fn = typeMap[record.type];
      if (!fn) throw new Error("Unknown MSA study type");
      await fn(record.study_id);
      message.success(t("study.deleteSuccess"));
      await fetchStudies();
    } catch (e: unknown) {
      const err = e as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || t("study.deleteFailed"));
    } finally {
      setDeleting(false);
    }
  };

  const typeToRoute = (type: string): string => {
    return MSA_TYPE_KEY[type] || "grr";
  };

  const columns = [
    {
      title: t("study.columns.studyNo"),
      dataIndex: "study_no",
      width: 160,
      render: (no: string) => <span className="qf-mono">{no}</span>,
    },
    {
      title: t("study.columns.type"),
      dataIndex: "type",
      width: 90,
      render: (type: string) => {
        return <StatusBadge status={typeVariant(type)}>{typeLabel(type)}</StatusBadge>;
      },
    },
    { title: t("study.columns.title"), dataIndex: "title" },
    {
      title: t("study.columns.gauge"),
      dataIndex: "gauge_name",
      render: (v: string | null) => v || "—",
    },
    {
      title: t("study.columns.status"),
      dataIndex: "status",
      width: 100,
      render: (status: string) => {
        return <StatusBadge status={statusVariant(status)}>{statusLabel(status)}</StatusBadge>;
      },
    },
    {
      title: t("study.columns.studyDate"),
      dataIndex: "study_date",
      width: 120,
      render: (v: string | null) => (v ? dayjs(v).format("YYYY-MM-DD") : "—"),
    },
    {
      title: tc("table.operations"),
      width: 160,
      render: (_: unknown, record: MsaStudyOverview) => (
        <Space size="small">
          <Button
            size="small"
            icon={<EyeOutlined />}
            onClick={() => navigate(`/msa/studies/${typeToRoute(record.type)}/${record.study_id}`)}
          >
            {tc("actions.view")}
          </Button>
          {canEdit('msa') && ["draft", "ongoing"].includes(record.status) && (
            <Popconfirm
              title={t("study.confirmDelete", { number: record.study_no, name: record.title })}
              okText={tc("actions.delete")}
              okButtonProps={{ danger: true, loading: deleting }}
              cancelButtonProps={{ disabled: deleting }}
              onConfirm={() => handleDelete(record)}
            >
              <Button size="small" danger disabled={deleting} icon={<DeleteOutlined />}>
                {tc("actions.delete")}
              </Button>
            </Popconfirm>
          )}
        </Space>
      ),
    },
  ];

  const counts = {
    grr: studies.filter((s) => MSA_TYPE_KEY[s.type] === "grr").length,
    bias: studies.filter((s) => MSA_TYPE_KEY[s.type] === "bias").length,
    linearity: studies.filter((s) => MSA_TYPE_KEY[s.type] === "linearity").length,
    stability: studies.filter((s) => MSA_TYPE_KEY[s.type] === "stability").length,
    attribute: studies.filter((s) => MSA_TYPE_KEY[s.type] === "attribute").length,
  };

  return (
    <PageShell title={t("study.title")} subtitle={t("title")}>
      <Row gutter={[16, 16]} style={{ marginBottom: 24 }}>
        <Col xs={12} lg={4}>
          <DataCard title={t("study.counts.grr")} noPadding>
            <Statistic
              value={counts.grr}
              valueStyle={{ fontFamily: "var(--qf-font-mono)", color: "var(--qf-cyan)" }}
            />
          </DataCard>
        </Col>
        <Col xs={12} lg={5}>
          <DataCard title={t("study.counts.bias")} noPadding>
            <Statistic
              value={counts.bias}
              valueStyle={{ fontFamily: "var(--qf-font-mono)", color: "var(--qf-blue)" }}
            />
          </DataCard>
        </Col>
        <Col xs={12} lg={5}>
          <DataCard title={t("study.counts.linearity")} noPadding>
            <Statistic
              value={counts.linearity}
              valueStyle={{ fontFamily: "var(--qf-font-mono)", color: "var(--qf-purple)" }}
            />
          </DataCard>
        </Col>
        <Col xs={12} lg={5}>
          <DataCard title={t("study.counts.stability")} noPadding>
            <Statistic
              value={counts.stability}
              valueStyle={{ fontFamily: "var(--qf-font-mono)", color: "var(--qf-amber)" }}
            />
          </DataCard>
        </Col>
        <Col xs={12} lg={5}>
          <DataCard title={t("study.counts.attribute")} noPadding>
            <Statistic
              value={counts.attribute}
              valueStyle={{ fontFamily: "var(--qf-font-mono)", color: "var(--qf-green)" }}
            />
          </DataCard>
        </Col>
      </Row>

      <DataCard
        title={t("study.title")}
        extra={
          <Space>
            {canCreate('msa') && (
              <Button type="primary" icon={<PlusOutlined />} onClick={() => setCreateModalOpen(true)}>
                {t("study.new")}
              </Button>
            )}
            <Button icon={<ReloadOutlined />} disabled={loading} onClick={fetchStudies}>
              {tc("actions.refresh")}
            </Button>
          </Space>
        }
      >
        <Space style={{ marginBottom: 16 }} wrap>
          <Input
            placeholder={t("study.searchPlaceholder")}
            allowClear
            style={{ width: 220 }}
            value={filterSearch}
            onChange={(e) => { setFilterSearch(e.target.value); setPage(1); }}
            onPressEnter={search}
          />
          <Select
            placeholder={t("study.columns.type")}
            allowClear
            style={{ width: 120 }}
            value={filterType}
            onChange={(v) => {
              setFilterType(v || undefined);
              setPage(1);
            }}
          >
            <Option value="GRR">{t("study.type.grr")}</Option>
            <Option value="偏倚">{t("study.type.bias")}</Option>
            <Option value="线性">{t("study.type.linearity")}</Option>
            <Option value="稳定性">{t("study.type.stability")}</Option>
            <Option value="计数型">{t("study.type.attribute")}</Option>
          </Select>
          <Select
            placeholder={t("study.columns.status")}
            allowClear
            style={{ width: 120 }}
            value={filterStatus}
            onChange={(v) => {
              setFilterStatus(v || undefined);
              setPage(1);
            }}
          >
            <Option value="draft">{t("study.status.draft")}</Option>
            <Option value="ongoing">{t("study.status.ongoing")}</Option>
            <Option value="completed">{t("study.status.completed")}</Option>
          </Select>
          <Button type="primary" loading={loading} onClick={search}>
            {tc("actions.search")}
          </Button>
        </Space>

        <Table
          className="qf-table"
          rowKey="study_id"
          columns={columns}
          dataSource={studies}
          locale={loadFailed ? { emptyText: <span role="alert">{t("study.listLoadFailed")}</span> } : undefined}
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

      <Modal
        title={t("study.new")}
        open={createModalOpen}
        onCancel={() => {
          setCreateModalOpen(false);
          createForm.resetFields();
        }}
        footer={null}
        destroyOnHidden
      >
        <Form form={createForm} layout="vertical">
          <Form.Item label={t("study.selectType")} name="study_type" rules={[{ required: true }]}>
            <Select placeholder={t("study.placeholders.selectType", { defaultValue: "选择研究类型" })}>
              <Option value="grr">{t("study.type.grr")}（{t("study.method.average_range")}）</Option>
              <Option value="bias">{t("study.type.bias")}</Option>
              <Option value="linearity">{t("study.type.linearity")}</Option>
              <Option value="stability">{t("study.type.stability")}</Option>
              <Option value="attribute">{t("study.type.attribute")}</Option>
            </Select>
          </Form.Item>
          <Button
            type="primary"
            block
            onClick={() => {
              const type = createForm.getFieldValue("study_type");
              if (!type) {
                message.error(t("study.selectTypeRequired"));
                return;
              }
              navigate(`/msa/studies/${type}/new`);
            }}
          >
            {t("study.next")}
          </Button>
        </Form>
      </Modal>
    </PageShell>
  );
}
