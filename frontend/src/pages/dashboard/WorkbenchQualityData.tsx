import { useEffect, useState } from "react";
import { Alert, Button, Empty, Space, Spin } from "antd";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";
import { getWorkbenchQuality, type WorkbenchMetricKey } from "../../api/dashboard";
import { DataCard } from "../../components/design";

const metrics: WorkbenchMetricKey[] = ["open_capa", "abnormal_iqc", "active_scar"];

export default function WorkbenchQualityData({ factoryId, productLine, revision }: {
  factoryId: string | null;
  productLine: string | null;
  revision: number;
}) {
  const { t } = useTranslation("dashboard");
  const [data, setData] = useState<Awaited<ReturnType<typeof getWorkbenchQuality>>>();
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setData(undefined);
    setFailed(false);
    getWorkbenchQuality(productLine || undefined).then((value) => {
      if (!cancelled) setData(value);
    }).catch(() => { if (!cancelled) setFailed(true); });
    return () => { cancelled = true; };
  }, [factoryId, productLine, revision, retry]);

  return (
    <DataCard title={t("workbench.quality")}>
      {failed && <Alert type="warning" message={t("workbench.unavailable")}
        action={<Button size="small" onClick={() => setRetry((value) => value + 1)}>{t("workbench.retry")}</Button>} />}
      {!failed && !data && <Spin />}
      {data?.scope_status === "no_access" && <Empty description={t("workbench.noScope")} />}
      {data?.scope_status === "available" && (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 160px), 1fr))", gap: 12 }}>
          {metrics.map((key) => {
            const metric = data.quality_data?.[key];
            if (!metric) return null;
            const count = metric.status === "known" ? metric.count : t("workbench.unavailable");
            return (
              <div key={key} style={{ padding: 12, border: "1px solid var(--qf-border, #dedede)", borderRadius: 6 }}>
                <Space direction="vertical" size={3}>
                  {metric.count === null
                    ? <strong>{t(`workbench.metrics.${key}`)} · {count}</strong>
                    : <Link to={metric.detail_url}>{t(`workbench.metrics.${key}`)} · {count}</Link>}
                  <small>{metric.period_start} – {metric.period_end}</small>
                  {metric.status === "partial" && <small>{t("workbench.knownSubtotal", { count: metric.known_count })}</small>}
                  {metric.reason && <small>{metric.reason}</small>}
                </Space>
              </div>
            );
          })}
        </div>
      )}
    </DataCard>
  );
}
