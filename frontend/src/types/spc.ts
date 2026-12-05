export interface InspectionCharacteristic {
  ic_id: string;
  ic_code: string;
  product_line: string;
  process_name: string;
  characteristic_name: string;
  unit?: string | null;
  control_plan_version_id?: string | null;
  control_plan_item_id?: string | null;
  gauge_id?: string | null;
  measurement_method?: string | null;
  sampling_frequency?: string | null;
  msa_required?: boolean;
  spec_upper: number | null;
  spec_lower: number | null;
  target_value?: number;
  chart_type: "xbar_r" | "imr" | "histogram" | "p" | "np" | "c" | "u";
  subgroup_size: number;
  control_limits_locked: boolean;
  rules_config: Record<string, boolean>;
  created_by_id: string;
  created_at: string;
  updated_at: string;
}

export interface InspectionCharacteristicListResponse {
  items: InspectionCharacteristic[];
  total: number;
  page: number;
  page_size: number;
}

export interface CreateICRequest {
  product_line?: string;
  process_name: string;
  characteristic_name: string;
  spec_upper?: number | null;
  spec_lower?: number | null;
  unit?: string;
  product_no?: string;
  spec_version?: string;
  rules_version?: string;
  capability_criterion?: CapabilityCriterion;
  control_plan_version_id?: string;
  control_plan_item_id?: string;
  target_value?: number;
  chart_type: "xbar_r" | "imr" | "histogram" | "p" | "np" | "c" | "u";
  subgroup_size?: number;
  rules_config?: Record<string, boolean>;
}

export interface SPCMeasurementSource {
  document_no: string;
  version: string;
  control_plan_version_id: string;
  control_plan_item_id: string;
  process_name: string;
  characteristic_name: string;
  unit?: string | null;
}

export interface SampleBatch {
  batch_id: string;
  ic_id: string;
  batch_no: string;
  sampled_at: string;
  subgroup_size: number;
  values: number[];
  sample_record_id?: string | null;
  replaces_batch_id?: string | null;
  inspected_count?: number;
  defect_count?: number;
}

export interface ChartDataPoint {
  batch_index: number;
  batch_id?: string;
  batch_no: string;
  sampled_at: string;
  x_value?: number;
  r_value?: number;
  alarm_flags: number[];
  range_alarm_flags?: number[];
}

export interface ControlLimits {
  ucl?: number;
  lcl?: number;
  cl?: number;
  r_ucl?: number;
  r_lcl?: number;
  r_cl?: number;
  ucl_list?: number[];
  lcl_list?: number[];
  status?: "insufficient_subgroups" | "zero_variation";
}

export interface ControlLimitSnapshot {
  snapshot_id: string;
  ic_id: string;
  ucl: number;
  lcl: number;
  cl: number;
  r_ucl?: number;
  r_lcl?: number;
  r_cl?: number;
  version_no: number;
  is_active: boolean;
  is_locked: boolean;
  calculated_at: string;
  created_at: string;
}

export interface ChartDataResponse {
  chart_type: string;
  data_points: ChartDataPoint[];
  limits: ControlLimits;
  total_batches: number;
  active_snapshot?: ControlLimitSnapshot;
}

export interface CapabilityResponse {
  cp: number | null;
  cpk: number | null;
  cpu: number | null;
  cpl: number | null;
  pp: number | null;
  ppk: number | null;
  ppu: number | null;
  ppl: number | null;
  theoretical_ppm: number | null;
  actual_ppm: number | null;
  observed_nonconforming_count?: number | null;
  observed_sample_count?: number | null;
  criterion?: CapabilityCriterion | null;
  alternative_evidence?: { inspected_count: number; nonconforming_count: number; criterion_version: string } | null;
  status: "pending_evaluation" | "达标" | "未达标";
  grade: string;
  advice: string;
}

export interface CapabilityCriterion {
  version: string;
  method?: "capability_index" | "batch_conformance";
  index?: "cp" | "cpk" | "cpu" | "cpl" | "pp" | "ppk" | "ppu" | "ppl";
  threshold?: number;
  minimum_sample_count: number;
}

export interface SPCAlarm {
  alarm_id: string;
  ic_id: string;
  batch_id?: string;
  control_limit_snapshot_id?: string | null;
  rule_no: number;
  series?: "main" | "range" | null;
  triggered_at: string;
  severity: "critical" | "major" | "minor";
  status: "open" | "acknowledged" | "pending_review" | "closed";
  previous_alarm_id?: string | null;
  closed_at?: string | null;
  reaction?: SPCReaction | null;
  linked_capa_id?: string;
  acknowledged_by_id?: string;
  acknowledged_at?: string;
  confirmed_fmea_id?: string;
  confirmed_fmea_node_id?: string;
}

export interface SPCReactionInput {
  containment: string;
  affected_batches: string[];
  cause: string;
  owner: string;
  due_at: string;
  recheck_reference: string;
  recovery_evidence: string;
  expected_version?: number;
}

export interface SPCReactionPlan {
  document_no: string;
  version_id: string;
  version: string;
  reaction_plan: string;
}

export interface SPCReaction extends SPCReactionInput {
  version: number;
  recorded_at: string;
  recorded_by_id: string;
  review_reason?: string | null;
}

export interface SPCReactionContext {
  alarm: SPCAlarm;
  batch_no: string | null;
  plans: SPCReactionPlan[];
}

export interface SPCAlarmListResponse {
  items: SPCAlarm[];
  total: number;
  page: number;
  page_size: number;
}

export interface FMEAMatch {
  node_id: string;
  name: string;
  node_type: string;
  fmea_id: string;
  document_no: string;
  match_source: "control_plan" | "process_name" | "characteristic_name";
  match_score: number;
  rpn: number;
  ap: string;
  severity: number;
  occurrence: number;
  detection: number;
  path: string;
  cause_preview: string[];
  control_count: number;
}

export interface FMEAMatchResponse {
  alarm_id: string;
  ic_code: string;
  process_name: string;
  characteristic_name: string;
  recommendations: FMEAMatch[];
  has_confirmed: boolean;
  confirmed_fmea_id: string | null;
  confirmed_fmea_node_id: string | null;
}

export interface ConfirmFMEARequest {
  fmea_id: string;
  node_id: string;
}
