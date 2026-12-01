import type { DashboardWidgetsData } from "./widgets/types";
import type { ModuleKey } from "../../hooks/usePermission";

type CanView = (module: ModuleKey) => boolean;

/** KPI number card drill-down: single link */
export interface KpiLinkDrilldown {
  kind: "link";
  url: string;
  /** true when the user lacks view permission for the target module (card greyed out and disabled) */
  disabled: boolean;
}

/** KPI number card drill-down: dropdown menu (todo items expanded per category) */
export interface KpiMenuDrilldownItem {
  /** dashboard under the namespace i18n key */
  labelKey: string;
  url: string;
  count?: number;
  disabled: boolean;
}

export interface KpiMenuDrilldown {
  kind: "menu";
  items: KpiMenuDrilldownItem[];
}

export type KpiDrilldown = KpiLinkDrilldown | KpiMenuDrilldown | null;

/** alert row drill-down: go to detail page */
export interface AlertRowDrilldown {
  url: string;
}

/**
 * Dashboard KPI card -> drill-down target.
 * - Single-link card: returns {kind:'link', url, disabled}, disabled=true without permission.
 * - Todo card: returns {kind:'menu', items}, each entry checks permission separately.
 * - Monthly trend card / unknown type: returns null (not clickable).
 */
export function getKpiDrilldown(
  type: string,
  data: DashboardWidgetsData,
  canView: CanView,
): KpiDrilldown {
  switch (type) {
    case "kpi_overdue_tasks":
      return { kind: "link", url: "/capa?overdue=true", disabled: !canView("capa") };
    case "kpi_high_risk_items":
      return { kind: "link", url: "/fmea?high_rpn=true", disabled: !canView("fmea") };
    case "spc_abnormal_count":
      return { kind: "link", url: "/spc?abnormal=true", disabled: !canView("spc") };
    case "msa_gauge_expiry":
      return { kind: "link", url: "/msa/gauges?expiring=30d", disabled: !canView("msa") };
    case "iqc_pending_inspections":
      return { kind: "link", url: "/iqc/inspections?status=pending", disabled: !canView("iqc") };
    case "mes_equipment_status":
      return { kind: "link", url: "/mes/dashboard", disabled: !canView("mes") };
    case "kpi_pending_actions": {
      const b = data.kpi?.pending_breakdown ?? {};
      return {
        kind: "menu",
        items: [
          { labelKey: "drilldown.pendingFmea", url: "/fmea?pending=true", count: b.fmea ?? 0, disabled: !canView("fmea") },
          { labelKey: "drilldown.pendingCapa", url: "/capa?pending_action=true", count: b.capa ?? 0, disabled: !canView("capa") },
          { labelKey: "drilldown.pendingComplaint", url: "/customer-quality?status=open", count: b.complaint ?? 0, disabled: !canView("customer_quality") },
        ],
      };
    }
    default:
      return null;
  }
}

/**
 * Alert list row -> detail page URL.
 * Returns null without view permission for the module or without entity ID (row greyed out, not interactive).
 */
export function getAlertRowDrilldown(
  type: string,
  item: { fmea_id?: string; report_id?: string; supplier_id?: string },
  canView: CanView,
): AlertRowDrilldown | null {
  switch (type) {
    case "alert_high_rpn_fmea":
      if (!canView("fmea") || !item.fmea_id) return null;
      return { url: `/fmea/${item.fmea_id}` };
    case "alert_overdue_capa":
      if (!canView("capa") || !item.report_id) return null;
      return { url: `/capa/${item.report_id}` };
    case "alert_high_ppm_suppliers":
      if (!canView("supplier") || !item.supplier_id) return null;
      return { url: `/suppliers/quality/${item.supplier_id}` };
    default:
      return null;
  }
}
