import React, { useState, useEffect } from "react";
import { Row, Col, Statistic, Button } from "antd";
import { WarningOutlined, AlertOutlined, ReloadOutlined } from "@ant-design/icons";
import { message } from "antd";
import { useTranslation } from "react-i18next";
import RiskMatrixChart from "./components/RiskMatrixChart";
import AlertTable from "./components/AlertTable";
import { riskAlertApi } from "../../api/supplierRisk";
import { useProductLineStore } from "../../store/productLineStore";
import { usePermission } from "../../hooks/usePermission";
import { PageShell, DataCard } from "../../components/design";
import type { RiskDashboard } from "../../types";

const SupplierRiskPage: React.FC = () => {
  const { t } = useTranslation("supplierRisk");
  const { t: tc } = useTranslation("common");
  const [dashboard, setDashboard] = useState<RiskDashboard | null>(null);
  const [evaluating, setEvaluating] = useState(false);
  const selected = useProductLineStore((s) => s.selected);
  const { canApprove } = usePermission();

  const fetchDashboard = async () => {
    try {
      const res = await riskAlertApi.dashboard(selected ? { product_line_code: selected } : undefined);
      setDashboard(res.data);
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    fetchDashboard();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected]);

  const evaluateAll = async () => {
    setEvaluating(true);
    try {
      await riskAlertApi.evaluateAll(selected ? { product_line_code: selected } : undefined);
      message.success(t("page.evaluateSuccess"));
      fetchDashboard();
    } catch {
      message.error(t("page.evaluateFailed"));
    } finally {
      setEvaluating(false);
    }
  };

  return (
    <PageShell
      title={t("page.title")}
      actions={canApprove("supplier_risk") && (
        <Button type="primary" icon={<ReloadOutlined />} loading={evaluating} onClick={evaluateAll}>
          {t("page.evaluateAll")}
        </Button>
      )}
    >
      <Row gutter={[16, 16]} style={{ marginBottom: 24 }}>
        <Col xs={12} lg={6}>
          <DataCard title={null}>
            <Statistic
              title={t("page.highRiskSuppliers")}
              value={dashboard?.high_risk_count ?? 0}
              prefix={<WarningOutlined />}
              valueStyle={{ color: "#fa8c16" }}
            />
          </DataCard>
        </Col>
        <Col xs={12} lg={6}>
          <DataCard title={null}>
            <Statistic
              title={t("page.criticalRisk")}
              value={dashboard?.critical_risk_count ?? 0}
              prefix={<AlertOutlined />}
              valueStyle={{ color: "#f5222d" }}
            />
          </DataCard>
        </Col>
        <Col xs={12} lg={6}>
          <DataCard title={null}>
            <Statistic title={t("page.openAlerts")} value={dashboard?.open_alert_count ?? 0} />
          </DataCard>
        </Col>
        <Col xs={12} lg={6}>
          <DataCard title={null}>
            <Statistic title={t("page.avgRiskScore")} value={dashboard?.avg_risk_score ?? 0} precision={1} />
          </DataCard>
        </Col>
      </Row>

      <DataCard title={t("page.riskMatrixTitle")} style={{ marginBottom: 24 }}>
        {dashboard && dashboard.supplier_risk_points.length > 0 ? (
          <RiskMatrixChart data={dashboard.supplier_risk_points} />
        ) : (
          <div style={{ textAlign: "center", padding: 48, color: "#999" }}>{tc("empty.data")}</div>
        )}
      </DataCard>

      <DataCard title={t("page.alertListTitle")}>
        <AlertTable productLineCode={selected} onRefresh={fetchDashboard} />
      </DataCard>
    </PageShell>
  );
};

export default SupplierRiskPage;
