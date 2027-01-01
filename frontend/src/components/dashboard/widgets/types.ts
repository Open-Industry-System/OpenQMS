import type { ModuleKey } from "../../../hooks/usePermission";
import type { QualityGoalPeriodSummary } from "../../../types";

export type WidgetCategory = "kpi" | "alert" | "chart" | "list" | "ai";

export interface WidgetMeta {
  type: string;
  nameKey: string;
  category: WidgetCategory;
  defaultSize: { w: number; h: number };
  minSize: { w: number; h: number };
  module: ModuleKey;
}

export interface WidgetLayoutItem {
  i: string;
  type: string;
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface DashboardLayoutConfig {
  lg: WidgetLayoutItem[];
}

export interface QualityTrendMetadata {
  omitted_modules?: string[];
  available_modules?: string[];
  scope_description?: string;
  selected_product_line?: string | null;
}

export type QualityTrendRiskLevel = "low" | "medium" | "high" | "insufficient_data";

export interface QualityTrendSummary {
  risk_level?: QualityTrendRiskLevel;
  headline?: string;
  evidence?: Array<{ id?: string; label?: string; value?: number; trend?: string; severity?: string }>;
  actions?: Array<{ priority?: string; text?: string }>;
  data_window_days?: number;
  generated_at?: string;
  evidence_hash?: string;
  scope_hash?: string;
  ai_available?: boolean;
  metadata?: QualityTrendMetadata;
}

export interface QualityTrendInterpretation {
  summary: string;
  possible_causes: string[];
  impact_scope: string[];
  recommended_actions: Array<{ priority?: string; action?: string; reason?: string }>;
  evidence_refs: string[];
  confidence: "low" | "medium" | "high";
  model: string;
  evidence_hash: string;
  scope_hash: string;
  generated_at: string;
  cached: boolean;
}

export interface QualityGoalWorkbenchTask {
  task_kind: "quality_goal_follow_up";
  task_id: string;
  title: string;
  due_date: string;
  period: string;
  kind: "complete_data" | "corrective_action";
  detail_url: string;
}

export interface InvestigationTask {
  task_kind: "agent_investigation";
  task_id: string;
  title: string;
  source_id: string;
  source_record_no: string;
  record_url: string;
  owner_name: string;
  factory_name: string;
  product_line_code: string;
  relationship: "assigned" | "history";
  status: import("../../../types/agentTask").TaskStatus;
  next_action: string;
  updated_at: string;
  related_records: { module: "iqc" | "scar" | "fmea"; number: string; url: string; version?: number }[];
}

export interface DashboardWidgetsData {
  quality_goals?: QualityGoalPeriodSummary[];
  my_tasks?: Array<{
    task_kind?: undefined;
    scar_id: string;
    scar_no: string;
    stage: "containment" | "corrective_plan" | "effectiveness";
    due_at: string;
    overdue: boolean;
    record_url: string;
  } | {
    task_kind: "iqc_impact_review";
    task_id: string;
    inspection_no: string;
    stage: "impact_review";
    record_url: string;
  } | {
    task_kind: "customer_audit" | "internal_audit" | "supplier_reassessment" | "customer_complaint_reply" | "management_review" | "supplier_risk" | "scar_review";
    task_id: string;
    title: string;
    due_date?: string | null;
    status: string;
    reason?: string | null;
    record_url: string;
  } | QualityGoalWorkbenchTask | InvestigationTask>;
  kpi: {
    pending_actions?: number;
    overdue_tasks?: number;
    high_risk_items?: number;
    month_trend?: number;
    pending_breakdown?: { fmea?: number; capa?: number; complaint?: number };
  };
  alerts: {
    high_rpn_fmeas?: Array<{ fmea_id: string; document_no: string; node_name: string; rpn: number }>;
    overdue_capas?: Array<{ report_id: string; document_no: string; overdue_days: number }>;
    high_ppm_suppliers?: Array<{ supplier_id: string; supplier_name: string; ppm: number }>;
  };
  recent_actions: Array<{
    log_id: string;
    record_id: string;
    table_name: string;
    entity_no: string;
    action: string;
    operated_at: string;
  }>;
  spc: {
    abnormal_count?: number;
    capability_summary?: { count: number; cpk_avg: number | null };
  };
  msa: {
    gauges_expiring_30d?: number;
  };
  iqc: {
    pending_inspections?: number;
  };
  mes: {
    equipment_running?: number;
    equipment_down?: number;
    equipment_idle?: number;
  };
  supplier: {
    ppm_trend?: Array<{ supplier_id: string; supplier_name: string; ppm: number }>;
  };
  quality_trend?: { summary?: QualityTrendSummary };
  errors: Record<string, string>;
}

export interface WidgetProps {
  data: DashboardWidgetsData;
  loading: boolean;
  error: boolean;
  onRetry: () => void;
}
