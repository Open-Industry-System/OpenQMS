import { useState } from "react";
import { Dropdown } from "antd";
import { ClockCircleOutlined } from "@ant-design/icons";
import { useTranslation } from "react-i18next";
import KPICard from "../KPICard";
import { useKpiDrilldown } from "../useDashboardDrilldown";
import type { WidgetProps } from "./types";

export default function KpiPendingWidget({ data, loading, error, onRetry }: WidgetProps) {
  const { t } = useTranslation("dashboard");
  const value = data.kpi?.pending_actions ?? 0;
  const drilldown = useKpiDrilldown("kpi_pending_actions", data);
  const [open, setOpen] = useState(false);

  const card = (
    <KPICard
      title={t("widget.pendingActions")}
      value={value}
      status={value > 0 ? "warning" : "success"}
      icon={<ClockCircleOutlined />}
      loading={loading}
      error={error}
      onRetry={onRetry}
      // card click toggles the menu (KPICard only fires onClick when not loading/error);
      // Enter/Space keydown via KPICard reuses the same path, so it is keyboard accessible.
      onClick={() => setOpen((o) => !o)}
    />
  );

  if (!drilldown.menuItems) return card;

  return (
    <Dropdown
      menu={{ items: drilldown.menuItems, onClick: ({ key }) => drilldown.onMenuClick?.(key) }}
      trigger={["click"]}
      open={open}
      onOpenChange={setOpen}
    >
      {card}
    </Dropdown>
  );
}
