import client from "./client";
import type {
  DashboardData,
  DashboardSummary,
  DashboardAlerts,
  DashboardRecentAction,
  DashboardWidgetLayoutConfig,
  DashboardWidgetData,
  QualityTrendInterpretation,
} from "../types";

export async function getDashboard(productLine?: string): Promise<DashboardData> {
  const resp = await client.get("/dashboard", { params: { product_line: productLine || undefined } });
  return resp.data;
}

export async function getDashboardSummary(productLine?: string): Promise<DashboardSummary> {
  const resp = await client.get("/dashboard/summary", { params: { product_line: productLine || undefined } });
  return resp.data;
}

export type WorkbenchMetricKey = "open_capa" | "abnormal_iqc" | "active_scar";
export interface WorkbenchMetric {
  status: "known" | "partial" | "unavailable";
  count: number | null;
  known_count: number;
  reason: string | null;
  period_start: string;
  period_end: string;
  as_of: string;
  detail_url: string;
}

export async function getWorkbenchQuality(productLine?: string) {
  const response = await client.get<{
    quality_data: Partial<Record<WorkbenchMetricKey, WorkbenchMetric>>;
    scope_status: "available" | "no_access";
  }>("/dashboard/summary", { params: { product_line: productLine } });
  return response.data;
}

export type WorkbenchTaskView = "team" | "shared" | "history";

export type WorkbenchTaskSummary = import("../components/dashboard/widgets/types").InvestigationTask | {
  task_kind?: "management_review" | "management_review_shared" | "agent_shared_result";
  task_id: string;
  title: string;
  source_record_no?: string;
  record_url?: string;
  due_date?: string | null;
  due_state?: "overdue" | "due_today" | "upcoming" | "unscheduled";
  relationship?: string;
  next_action?: string;
}

export async function getWorkbenchTaskView(view: WorkbenchTaskView, productLine?: string, page = 1) {
  const response = await client.get<{ items: WorkbenchTaskSummary[]; total: number }>("/dashboard/tasks", {
    params: { view, product_line: productLine, page, page_size: 20 },
  });
  return response.data;
}

export async function getDashboardAlerts(productLine?: string): Promise<DashboardAlerts> {
  const resp = await client.get("/dashboard/alerts", { params: { product_line: productLine || undefined } });
  return resp.data;
}

export async function getDashboardRecentActions(): Promise<DashboardRecentAction[]> {
  const resp = await client.get("/dashboard/recent-actions");
  return resp.data;
}

export async function getDashboardLayout(): Promise<{
  layout_id: string | null;
  layout_config: DashboardWidgetLayoutConfig;
}> {
  const resp = await client.get("/dashboard/layout");
  return resp.data;
}

export async function saveDashboardLayout(
  layoutConfig: DashboardWidgetLayoutConfig
): Promise<unknown> {
  const resp = await client.put("/dashboard/layout", { layout_config: layoutConfig });
  return resp.data;
}

export async function getDashboardWidgets(
  types: string[],
  productLine?: string
): Promise<DashboardWidgetData> {
  const resp = await client.get("/dashboard/widgets", {
    params: {
      types: types.join(","),
      product_line: productLine || undefined,
    },
  });
  return resp.data;
}

export async function interpretQualityTrend(params: { product_line?: string }): Promise<QualityTrendInterpretation> {
  const resp = await client.post("/dashboard/widgets/quality-trend/interpret", params);
  return resp.data;
}
