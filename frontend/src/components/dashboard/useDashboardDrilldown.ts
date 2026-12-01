import { useCallback } from "react";
import { useNavigate } from "react-router-dom";
import type { MenuProps } from "antd";
import { useTranslation } from "react-i18next";
import { usePermission } from "../../hooks/usePermission";
import type { DashboardWidgetsData } from "./widgets/types";
import { getKpiDrilldown, getAlertRowDrilldown } from "./dashboardDrilldown";

type MenuItem = NonNullable<MenuProps["items"]>[number];

export interface KpiDrilldownProps {
  /** click handler of link cards; for menu cards / non-clickable cards undefined */
  onClick?: () => void;
  /** true without permission for the target module (KPICard greyed out and disabled) */
  disabled: boolean;
  /** menu items of menu cards; for link cards undefined */
  menuItems?: MenuItem[];
  /** menu item click: key is the target URL */
  onMenuClick?: (key: string) => void;
}

/**
 * Connects the pure mapping getKpiDrilldown to navigate + permissions + i18n.
 * Link type -> returns onClick/disabled; menu type -> returns menuItems/onMenuClick.
 */
export function useKpiDrilldown(type: string, data: DashboardWidgetsData): KpiDrilldownProps {
  const navigate = useNavigate();
  const { canView } = usePermission();
  const { t } = useTranslation("dashboard");

  const config = getKpiDrilldown(type, data, canView);
  if (!config) return { onClick: undefined, disabled: false };
  if (config.kind === "link") {
    return {
      onClick: config.disabled ? undefined : () => navigate(config.url),
      disabled: config.disabled,
    };
  }
  const menuItems: MenuItem[] = config.items.map((it) => ({
    key: it.url,
    label: `${t(it.labelKey)}${it.count !== undefined ? ` (${it.count})` : ""}`,
    disabled: it.disabled,
  }));
  return {
    onClick: undefined,
    disabled: false,
    menuItems,
    onMenuClick: (key: string) => navigate(key),
  };
}

export interface AlertDrilldownInfo {
  clickable: boolean;
  onClick?: () => void;
}

/** alert row drill-down: returns clickable + onClick per row */
export function useAlertDrilldown(type: string) {
  const navigate = useNavigate();
  const { canView } = usePermission();
  return useCallback(
    (item: { fmea_id?: string; report_id?: string; supplier_id?: string }): AlertDrilldownInfo => {
      const d = getAlertRowDrilldown(type, item, canView);
      if (!d) return { clickable: false };
      return { clickable: true, onClick: () => navigate(d.url) };
    },
    [type, navigate, canView],
  );
}
