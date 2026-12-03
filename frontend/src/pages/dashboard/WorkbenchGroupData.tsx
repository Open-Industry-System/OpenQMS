import { useEffect, useState } from "react";
import { Alert, Button, Empty, Space, Spin, Table } from "antd";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";
import { getFactoryQualityRecords, getGroupDashboard, type FactoryKPI, type FactoryQualityRecord } from "../../api/group";
import { DataCard } from "../../components/design";

export default function WorkbenchGroupData({ factoryId, productLine, revision }: {
  factoryId: string | null;
  productLine: string | null;
  revision: number;
}) {
  const { t } = useTranslation("dashboard");
  const [rows, setRows] = useState<FactoryKPI[]>();
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  const [currentOnly, setCurrentOnly] = useState(false);
  const [selected, setSelected] = useState<FactoryKPI>();
  const [records, setRecords] = useState<FactoryQualityRecord[]>();
  const [recordsFailed, setRecordsFailed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setRows(undefined);
    setFailed(false);
    setSelected(undefined);
    const scope = currentOnly ? { factory_id: factoryId || undefined, product_line: productLine || undefined } : undefined;
    getGroupDashboard(scope).then(({ data }) => {
      if (!cancelled) setRows(data.factories);
    }).catch(() => { if (!cancelled) setFailed(true); });
    return () => { cancelled = true; };
  }, [factoryId, productLine, revision, retry, currentOnly]);

  useEffect(() => {
    if (!selected) return;
    let cancelled = false;
    setRecords(undefined);
    setRecordsFailed(false);
    const reference = selected.quality_data?.open_capa;
    getFactoryQualityRecords(selected.factory_id, "open_capa", {
      product_line: currentOnly ? productLine || undefined : undefined,
      period_start: reference?.period_start, period_end: reference?.period_end, as_of: reference?.as_of,
    }).then(({ data }) => {
      if (!cancelled) setRecords(data.items);
    }).catch(() => { if (!cancelled) setRecordsFailed(true); });
    return () => { cancelled = true; };
  }, [selected, currentOnly, productLine]);

  return (
    <DataCard title={t("workbench.group")} extra={
      <Button size="small" onClick={() => setCurrentOnly((value) => !value)}>
        {t(currentOnly ? "workbench.allAuthorized" : "workbench.currentScope")}
      </Button>
    }>
      {failed && <Alert type="warning" message={t("workbench.groupFailed")}
        action={<Button size="small" onClick={() => setRetry((value) => value + 1)}>{t("workbench.retry")}</Button>} />}
      {!failed && !rows && <Spin />}
      {rows && <Table<FactoryKPI> size="small" rowKey="factory_id" dataSource={rows} pagination={false} scroll={{ x: 590 }}
        locale={{ emptyText: t("workbench.noScope") }}
        columns={[
          { title: t("workbench.factory"), dataIndex: "factory_name", render: (_, row) => (
            <Space direction="vertical" size={0}>
              {row.factory_name}
              <small>{row.product_line_codes?.join(" · ")}</small>
            </Space>
          ) },
          { title: t("workbench.metrics.open_capa"), dataIndex: "open_capa_count", render: (value) => value ?? "—" },
          { title: t("workbench.metrics.abnormal_iqc"), dataIndex: "abnormal_iqc_count", render: (value) => value ?? "—" },
          { title: t("workbench.metrics.active_scar"), dataIndex: "open_scars", render: (value) => value ?? "—" },
          { key: "records", render: (_, row) => (
            <Button size="small" disabled={row.open_capa_count == null} onClick={() => setSelected(row)}>
              {t("workbench.factoryDetails", { factory: row.factory_name })}
            </Button>
          ) },
        ]} />}
      {selected && (
        <section aria-label={t("workbench.factoryDetails", { factory: selected.factory_name })} style={{ marginTop: 12 }}>
          {recordsFailed && <Alert type="warning" message={t("workbench.unavailable")} />}
          {!records && !recordsFailed && <Spin />}
          {records && (records.length ? <ul>{records.map((record) => (
            <li key={record.source_id}><Link to={record.detail_url}>{record.document_no}</Link> · {record.product_line_code}</li>
          ))}</ul> : <Empty description={t("workbench.noRecords")} />)}
        </section>
      )}
    </DataCard>
  );
}
