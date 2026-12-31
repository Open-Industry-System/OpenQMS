export interface AuditorInfo {
  is_auditor: boolean;
  qualifications: string[];
  last_qualification_date: string | null;
  qualification_basis?: string;
  minimum_annual_audits?: number;
}

export interface Factory {
  id: string;
  code: string;
  name: string;
  location?: string;
  is_active: boolean;
}

export interface AssignableRoleOption {
  role_key: string;
  name_zh: string;
  name_en: string;
}

export interface FactoryScope {
  accessible_factory_ids: string[] | null;  // null = all factories
  default_factory_id: string | null;
}

export interface User {
  user_id: string;
  username: string;
  display_name: string | null;
  email: string | null;
  role_key: string;
  legacy_role?: string | null;
  permissions: Record<string, number>;
  agent_task_runtime_enabled?: boolean;
  product_lines: { product_line_code: string; name?: string; factory_id?: string }[];
  bypass_row_level_security: boolean;
  is_active: boolean;
  updated_at?: string | null;
  auditor_info?: AuditorInfo;
  factory_scope?: FactoryScope | null;
  factories?: Factory[];
  tenant_id?: string;
}

export interface LoginRequest {
  username: string;
  password: string;
}

export interface TokenResponse {
  access_token: string;
  token_type: string;
  user: User;
}

export type PfmeaEffectStatus = 'assessed' | 'pending_verification' | 'no_impact' | 'not_applicable';
export interface Characteristic {
  id: string;
  kind: "product" | "process";
  name: string;
  specification: string | null;
  unit: string | null;
  classification: string | null;
  reference: string | null;
  related_product_characteristic_ids: string[];
}

export interface CharacteristicSourceRef {
  mapping_version: number;
  fmea_id: string;
  step_id: string;
  function_id: string;
  work_element_id: string | null;
  characteristic_id: string;
  accepted_source_version_id: string | null;
}

export interface GraphNode {
  id: string;
  type: string;
  name: string;
  process_number?: string;
  classification?: string;
  requirement?: string;
  specification?: string;
  characteristics?: Characteristic[] | null;
  severity: number;
  severity_plant?: number;
  severity_customer?: number;
  severity_user?: number;
  effect_assessments?: Partial<Record<'plant' | 'customer' | 'user', {
    status: PfmeaEffectStatus;
    effect?: string;
    evidence?: string;
  }>>;
  occurrence: number;
  detection: number;
  work_element_id?: string;
  process_step_id?: string;
  responsible?: string;
  due_date?: string;
  status?: string;
  action_taken?: string;
  completion_date?: string;
  verification_evidence?: string;
  revised_severity?: number;
  revised_occurrence?: number;
  revised_detection?: number;
  ap?: string;
  revised_ap?: string;
  // FailureCause/FailureMode 风险处置字段（Step6 优化门禁）
  control_sufficiency_reason?: string;
  risk_acceptance_reason?: string;
  management_review_evidence?: string;
  p_diagram?: {
    inputs: string[];
    outputs: string[];
    controls: string[];
    noise_factors: string[];
  };
  // DesignParameter fields (DFMEA-02)
  value?: number;
  tolerance_upper?: number;
  tolerance_lower?: number;
  unit?: string;
  // Interface fields (DFMEA-03)
  interface_type?: 'physical' | 'electrical' | 'software' | 'thermal' | 'communication';
}

export interface GraphEdge {
  source: string;
  target: string;
  type: string;
}

export interface WizardScope {
  scope?: string;
  purpose?: string;
  team?: string;
  timeframe?: string;
  tool?: string;
  task?: string;
  trend?: string;
  wizard_completed?: boolean;
}

export interface GraphData {
  nodes: GraphNode[];
  edges: GraphEdge[];
  wizardScope?: WizardScope;
  result?: string;
}

export interface FMEADocument {
  fmea_id: string;
  document_no: string;
  title: string;
  fmea_type: string;
  product_line_code: string;
  factory_id?: string | null;
  status: string;
  version: number;
  graph_data: GraphData;
  lock_version: number;
  created_by: string | null;
  created_at: string;
  updated_at: string;
  approved_by: string | null;
  approved_at: string | null;
}

export interface PaginatedResponse<T> {
  items: T[];
  total: number;
  page: number;
  page_size: number;
}

export type FMEAListResponse = PaginatedResponse<FMEADocument>;

export interface SupplierRiskInputProjection {
  input_id: string;
  status: "pending" | "processing" | "processed" | "error";
  repeat_suggested: boolean | null;
  repeat_detection_status: "matched" | "not_matched" | "unavailable";
  repeat_confirmed: boolean | null;
  matched_capa_nos: string[];
  evaluated_risk_level: string | null;
  evaluated_risk_score: number | null;
  evaluated_at?: string | null;
  linked_alert: { alert_id: string; risk_level: string } | null;
}

export interface CAPAReport {
  material_version?: string;
  entry_phase?: "legacy" | "draining" | "switched";
  entry_epoch?: number;
  report_id: string;
  document_no: string;
  title: string;
  product_line_code: string;
  status: string;
  severity: string;
  d1_team: { name: string; role: string; user_id?: string }[];
  d2_description: string | null;
  d3_interim: string | null;
  d4_root_cause: string | null;
  d5_correction: string | null;
  d6_verification: string | null;
  d7_prevention: string | null;
  d8_closure: string | null;
  fmea_ref_id: string | null;
  fmea_node_id: string | null;
  due_date: string | null;
  d4_retry_count: number;
  created_by: string | null;
  created_at: string;
  updated_at: string;
  scar_ref_id?: string | null;
  supplier_id?: string | null;
  supplier_no?: string | null;
  supplier_name?: string | null;
  part_no?: string | null;
  part_revision?: string | null;
  lot_no?: string | null;
  sources?: Array<{ kind: string; document_no: string; record_id?: string }>;
  d2_fact?: CapaProblemFact | null;
  linked_scar?: {
    scar_id: string;
    scar_no: string;
    status: string;
    supplier_id: string;
  } | null;
  supplier_risk_input?: SupplierRiskInputProjection | null;
  d3_affected_lots?: string[];
  lateral_diffusion?: LateralDiffusionProjection | null;
}

export interface CapaProblemFact {
  process_step: string;
  part_no: string;
  part_revision: string;
  lot_no: string;
  characteristic: string;
  lot_quantity: number;
  sample_size: number;
  sample_nonconforming: number;
  lot_nonconforming?: number;
  unit: "mm";
  recorded_mm: number[];
  attachments: Array<{ reference: string; lot_no: string }>;
}

export type CAPAListResponse = PaginatedResponse<CAPAReport>;

/** Lateral diffusion projection after D8 close (US-E2E-01.9). */
export interface LateralDiffusionProjection {
  check_id: string;
  status: "done" | "empty";
  llm_status: "done" | "skipped";
  truncated: boolean;
  similar_products: Array<{
    product_type_code: string;
    product_type_name?: string;
    hit_criteria: string[];
    suggestion_direction: string | null;
    product_lines: Array<{ code: string; factory_id: string; name?: string }>;
    evidence?: Record<string, unknown[]>;
  }>;
  decision: "notified" | "skipped" | null;
  notifications: Array<{
    notification_id: string;
    product_type_code: string;
    product_line_code: string | null;
    recipient_label: string;
    decision: "notified" | "skipped";
    status: "notified" | "pending" | "processed";
  }>;
}

export interface RelatedCAPAItem {
  report_id: string;
  document_no: string;
  title: string;
  status: string;
  product_line_code?: string;
  link_sources?: string[];
}

/** Knowledge sink embedding lifecycle (US-E2E-01.8). */
export type KnowledgeEmbeddingStatus = "pending" | "ready" | "failed";

export interface KnowledgeEntrySummary {
  entry_id: string;
  source_type: string;
  source_id: string;
  document_no: string;
  title: string;
  severity: string | null;
  product_line_code: string;
  factory_id: string;
  status: string;
  embedding_status: KnowledgeEmbeddingStatus | string;
  embedding_id: string | null;
  lesson_summary: string | null;
  tags: string[];
  created_at: string;
}

export interface KnowledgeEntryDetail extends KnowledgeEntrySummary {
  fields: Record<string, unknown>;
  content_hash?: string | null;
  llm_status?: string | null;
  updated_at?: string | null;
}

export type KnowledgeEntryListResponse = PaginatedResponse<KnowledgeEntrySummary>;

export interface SinkKnowledgeResponse {
  entry_id: string;
  source_type: string;
  source_id: string;
  document_no: string;
  title: string;
  embedding_status: KnowledgeEmbeddingStatus | string;
  content_hash?: string | null;
  llm_status?: string | null;
}

export interface KnowledgeSinkOutcomeDetail {
  outcome: "blocked" | "failed";
  reason?: string;
  message?: string;
}


export interface ReviewSkill {
  skill_id: string;
  tenant_schema: string | null;
  name: string;
  content: string;
  version: number;
  is_active: boolean;
}

export interface DashboardData {
  kpi: {
    total_fmea: number;
    approved_fmea: number;
    total_capa: number;
    open_capa: number;
    overdue_capa: number;
    avg_rpn: number;
    high_rpn_count: number;
    total_safety: number;
    pending_safety_approval: number;
    safety_suggestions: number;
    management_review: {
      total_reviews: number;
      closed_reviews: number;
      total_outputs: number;
      verified_outputs: number;
      pending_verification: number;
      completion_rate: number;
    };
  };
  trends: Record<string, unknown>;
  alerts: unknown[];
}

export interface DashboardSummary {
  pending_actions: number;
  overdue_tasks: number;
  high_risk_items: number;
  month_trend: number;
}

export interface DashboardAlerts {
  high_rpn_fmeas: Array<{
    fmea_id: string;
    document_no: string;
    node_name: string;
    rpn: number;
  }>;
  overdue_capas: Array<{
    report_id: string;
    document_no: string;
    overdue_days: number;
  }>;
  high_ppm_suppliers: Array<{
    supplier_id: string;
    supplier_name: string;
    ppm: number;
  }>;
}

export interface DashboardRecentAction {
  record_id: string;
  table_name: string;
  entity_no: string;
  action: string;
  operated_at: string;
}

export interface ControlPlanMeasurementLinks {
  gauge_id?: string | null;
  spc_chart_id?: string | null;
}

export interface ControlPlanItem extends ControlPlanMeasurementLinks {
  item_id: string;
  step_no: string;
  process_name: string;
  equipment: string;
  characteristic_no: string;
  product_characteristic: string;
  process_characteristic: string;
  special_class: string;
  specification_tolerance: string;
  evaluation_method: string;
  sample_size: string;
  sample_frequency: string;
  control_method: string;
  reaction_plan: string;
  source_fmea_node_id: string | null;
  source_characteristic_ref: CharacteristicSourceRef | null;
  sop_ref?: string;
  sort_order: number;
}

export interface ImportFromFMEARequest {
  fmea_id: string;
  source_fmea_version_id: string;
  expected_lock_version: number;
  step_ids: string[];
  preview_digest?: string;
  selected_candidate_keys?: string[];
}

export interface CharacteristicImportIssue {
  code: string;
  node_id: string;
  blocking: boolean;
  message: string;
}

export interface CharacteristicImportCandidate {
  candidate_key: string;
  action: "add" | "existing";
  item_id: string | null;
  source_ref: CharacteristicSourceRef;
  fields: Record<string, string | null>;
}

export interface CharacteristicImportPreview {
  source_fmea_version_id: string;
  expected_lock_version: number;
  mapping_version: number;
  preview_digest: string;
  items: CharacteristicImportCandidate[];
  issues: CharacteristicImportIssue[];
}

export interface ControlPlan {
  cp_id: string;
  document_no: string;
  title: string;
  fmea_ref_id: string | null;
  product_line_code: string;
  factory_id?: string | null;
  status: string;
  version: number;
  phase: string;
  part_no: string;
  part_name: string;
  contact_info: string;
  drawing_rev: string;
  org_factory: string;
  core_group: string;
  items: ControlPlanItem[];
  sync_pending: boolean;
  lock_version: number;
  created_by: string | null;
  updated_by: string | null;
  approved_by: string | null;
  created_at: string;
  updated_at: string;
  approved_at: string | null;
  customer_requirements?: { title: string; description: string; source_customer_id: string | null; synced_at: string | null; source: string }[];
}

export type ControlPlanListResponse = PaginatedResponse<ControlPlan>;

export interface QualityGoal {
  goal_id: string;
  doc_no: string;
  parent_id: string | null;
  level: number;
  product_line_code: string | null;
  name: string;
  target_value: string;
  actual_value: string | null;
  unit: string;
  period: string;
  owner_id: string;
  status: "draft" | "pending" | "active" | "archived";
  approved_by: string | null;
  approved_at: string | null;
  reject_reason: string | null;
  description: string | null;
  data_source_formula?: string;
  version?: number;
  latest_result_period?: string | null;
  created_at: string;
  updated_at: string;
}

export interface QualityGoalPeriodSummary {
  goal_id: string;
  name: string;
  period: string;
  unit: string;
  target_value: string;
  actual_value: string | null;
  gap: string | null;
  status: "achieved" | "not_achieved" | "no_activity" | "data_pending";
  confirmed: boolean;
}

export interface QualityGoalPeriodResult extends Omit<QualityGoalPeriodSummary, "name"> {
  result_id?: string;
  numerator?: number;
  denominator?: number;
  sources: {
    record_id?: string;
    source_number?: string;
    exclusion_reason?: string | null;
    judgment?: string;
    module: string;
    numerator: number;
    denominator: number;
  }[];
}

export interface QualityGoalListResponse {
  items: QualityGoal[];
  total: number;
  page: number;
  page_size: number;
}

export interface AuditProgram {
  program_id: string;
  program_no: string;
  program_year: number;
  audit_type: "system" | "process" | "product" | "customer";
  scope: string;
  criteria: string;
  status: "planned" | "active" | "completed";
  product_line_code?: string;
  process_codes?: string[];
  frequency_basis?: string;
  organizational_responsibilities?: string[];
  created_by: string;
  created_at: string;
}

export interface AuditPlan {
  audit_id: string;
  plan_no: string;
  program_id: string;
  audit_scope: string;
  audit_criteria: string;
  planned_date: string;
  actual_date: string | null;
  lead_auditor: string | null;
  team_members: { user_id: string; username: string }[];
  checklist: AuditChecklistItem[];
  status: "planned" | "in_progress" | "suspended" | "completed" | "cancelled";
  product_line_code?: string;
  audit_category: string;
  customer_name?: string;
  customer_id?: string;
  external_report_no?: string;
  customer_site?: string;
  product_id?: string;
  product_revision?: string;
  process_code?: string;
  customer_type?: string;
  audit_mode?: string;
  customer_confirmation_doc?: CustomerAuditAttachment[];
  factory_id?: string;
  closed_report_version?: number;
  created_by: string;
  created_at: string;
}

export interface AuditFinding {
  finding_id: string;
  audit_id: string;
  clause_ref: string | null;
  finding_type: "major_nc" | "minor_nc" | "ofi" | "observation";
  description: string;
  root_cause: string | null;
  correction: string | null;
  corrective_action: string | null;
  capa_ref_id: string | null;
  status: "open" | "in_progress" | "closed";
  due_date: string | null;
  closed_at: string | null;
  customer_confirmed: boolean;
  customer_confirmation_date: string | null;
  customer_confirmation_attachments: CustomerAuditAttachment[];
  customer_finding_no?: string;
  finding_no?: string;
  evidence_refs?: string[];
  shift?: string;
  follow_up?: {
    assignee_id?: string;
    due_date?: string;
    action_required: boolean;
    next_action?: string;
    assessment: string;
  };
  criteria_version?: number;
  process_code?: string;
  assignee_id?: string;
  current_submitted_version?: number;
  confirmation_history?: {
    evidence_version: number;
    decision: "corrective_action_accepted" | "plan_accepted" | "supplement_required";
    confirmer_name: string;
    missing_evidence?: string[];
  }[];
  created_by: string | null;
  created_at: string;
}

export interface AuditChecklistItem {
  item_no: string;
  clause: string;
  question: string;
  result: "符合" | "不符合" | "不适用" | "conforming" | "nonconforming" | "not_applicable" | "not_covered" | "";
  evidence: string;
  note: string;
  process_code?: string;
  shift?: string;
  reason?: string;
  limitation_reason?: string;
  follow_up_due_date?: string;
  samples?: {
    sample_id: string;
    taken_at: string;
    examiner_id: string;
    factory_id: string;
    product_line_code?: string;
    process_code: string;
    shift: string;
    evidence_refs: string[];
  }[];
}

export interface InternalAuditReportInput {
  report_date: string;
  criteria_version: string;
  actual_scope: { process_code: string; shift: string }[];
  uncovered_scope: { process_code: string; shift: string; reason: string; follow_up_due_date: string }[];
  finding_ids: string[];
  conclusion: string;
  supersedes_version?: number;
  change_reason?: string;
}

export interface InternalAuditReport extends InternalAuditReportInput {
  version: number;
  status: "draft" | "published";
  published_by?: string;
  published_at?: string;
  recipient_ids?: string[];
}

export interface AuditProgramListResponse {
  items: AuditProgram[];
  total: number;
  page: number;
  page_size: number;
}

export interface AuditPlanListResponse {
  items: AuditPlan[];
  total: number;
  page: number;
  page_size: number;
}

export interface AuditFindingListResponse {
  items: AuditFinding[];
  total: number;
  page: number;
  page_size: number;
}

export interface AuditStats {
  program_count: number;
  planned_count: number;
  in_progress_count: number;
  completed_count: number;
  open_findings: number;
  major_nc_count: number;
}

export interface SupplierSupplyScope {
  manufacturing_site: string;
  receiving_factory_id: string;
  product_line_code: string;
  part_no: string;
  part_revision: string;
  customer_name: string;
  effective_from: string;
  effective_to: string;
}

export interface Supplier {
  supplier_id: string;
  supplier_no: string;
  factory_id: string;
  name: string;
  short_name: string;
  contact_name: string | null;
  contact_phone: string | null;
  contact_email: string | null;
  address: string | null;
  product_scope: string | null;
  shared_profile_id?: string | null;
  unified_credit_code?: string | null;
  external_supplier_code?: string | null;
  manufacturing_site?: string | null;
  status: "pending_review" | "audit_required" | "approved" | "rejected" | "suspended";
  audit_plan_id: string | null;
  approval_scope?: SupplierSupplyScope | null;
  proposed_scope?: SupplierSupplyScope | null;
  approval?: {
    approval_no: string;
    approved_at: string;
    approver: string;
    audit?: { id: string; number: string } | null;
    ppap?: { id: string; number: string } | null;
  } | null;
  pending_changes?: Array<{ fields: Record<string, { before: string | null; after: string }>; reason: string; requested_at: string }>;
  suspension?: { supply_scope: SupplierSupplyScope; effective_at: string; in_transit_disposition: string } | null;
  reject_reason: string | null;
  created_by: string;
  created_at: string;
  updated_at: string;
}

export interface SupplierCertification {
  cert_id: string;
  supplier_id: string;
  cert_type: string;
  cert_no: string;
  issued_by: string | null;
  issue_date: string | null;
  expiry_date: string | null;
  file_url: string | null;
  manufacturing_site?: string | null;
  activity_scope?: string | null;
  verification_status?: "pending" | "verified" | "revoked" | null;
  verification_ref?: string | null;
  created_at: string;
}

export interface SupplierEvaluation {
  eval_id: string;
  supplier_id: string;
  eval_period: string;
  eval_type: "monthly" | "quarterly" | "annual" | "event";
  quality_score: number;
  delivery_score: number;
  service_score: number;
  capa_count: number;
  finding_count: number;
  premium_freight_count: number;
  customer_disruption_count: number;
  capa_penalty: number;
  finding_penalty: number;
  premium_freight_penalty: number;
  customer_disruption_penalty: number;
  total_score: number;
  grade: "A" | "B" | "C" | "D";
  notes: string | null;
  evaluated_by: string;
  created_at: string;
  status: "legacy" | "draft" | "pending_review" | "approved" | "returned";
  rule_version?: string | null;
  version?: number | null;
  source_type?: "iqc" | "scar" | null;
  source_id?: string | null;
  review_history?: { action: "submit" | "approve" | "return"; actor_id: string; decided_at: string; reason?: string | null }[];
}

export type SupplierListResponse = PaginatedResponse<Supplier>;

export interface SupplierStats {
  total_count: number;
  pending_review_count: number;
  approved_count: number;
  cert_expiry_30d_count: number;
}

export interface SupplierExpiryAlert {
  cert_id: string;
  supplier_id: string;
  supplier_name: string;
  supplier_short_name: string;
  cert_type: string;
  cert_no: string;
  expiry_date: string;
  days_remaining: number;
}

export interface ProductType {
  code: string;
  name: string;
  description: string | null;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

export interface ProductLine {
  code: string;
  name: string;
  factory_id?: string;
  is_active: boolean;
  product_type_code: string | null;
  created_at: string;
  updated_at: string;
}

export * from "./spc";
export * from "./msa";
export * from "./specialCharacteristic";
export * from "./plm";
export * from "./erp";

// --- Management Review ---
export interface ManagementReview {
  review_id: string;
  doc_no: string;
  title: string;
  review_date: string;
  actual_date: string | null;
  status: "draft" | "data_collected" | "in_review" | "closed";
  report_status: "none" | "draft" | "final";
  generated_report: ManagementReviewReport | null;
  product_line_code: string | null;
  product_line_codes?: string[] | null;
  period_start?: string | null;
  period_end?: string | null;
  as_of?: string | null;
  location: string | null;
  chair_person_id: string;
  participants: { user_id: string; name: string; role: string; department: string }[] | null;
  meeting_minutes: string | null;
  data_package: Record<string, unknown> | null;
  manual_inputs: Record<string, unknown> | null;
  attachments: { file_name: string; file_url: string; uploaded_at: string; uploaded_by: string }[] | null;
  created_by: string;
  updated_by: string | null;
  created_at: string;
  updated_at: string;
}

export interface ManagementReviewListResponse {
  items: ManagementReview[];
  total: number;
  page: number;
  page_size: number;
}

export interface ReviewOutput {
  output_id: string;
  review_id: string;
  category: "improvement_opportunity" | "system_change" | "resource_need";
  description: string;
  responsible_id: string | null;
  due_date: string | null;
  status: "pending" | "in_progress" | "completed" | "verified";
  completion_notes: string | null;
  verified_by: string | null;
  verified_at: string | null;
  verification_notes: string | null;
  verification_method?: string | null;
  source_ids?: string[];
  implementation_evidence?: string[];
  created_at: string;
  updated_at: string;
}

export interface ManagementReviewReportSection {
  key: string;
  title: string;
  source: "data_package" | "manual_input";
  base_text: string;
  ai_analysis: string;
  findings: string[];
  recommendations: string[];
  manual_text: string;
  data_snapshot: Record<string, unknown> | string | unknown[] | number | boolean | null;
}

export interface ManagementReviewReport {
  generated_at: string;
  generation_model: string;
  llm_enriched: boolean;
  sections: ManagementReviewReportSection[];
  executive_summary: string;
  overall_recommendations: string[];
  updated_at?: string | null;
  snapshot_id?: string | null;
  draft_version?: number | null;
  meeting_minutes?: string;
  attendees?: string[];
  conclusions?: { topic: string; finding: string; source_ids: string[]; snapshot_id: string }[];
  decisions?: {
    category: ReviewOutput["category"]; reason: string; source_ids: string[]; snapshot_id: string;
    action_required: boolean; responsible_id?: string; due_date?: string; verification_method?: string;
  }[];
  customer_action_plans?: Record<string, unknown>[];
}

export interface ReviewReportVersion {
  report_id: string;
  review_id: string;
  version_no: number;
  content: ManagementReviewReport;
  created_by: string;
  finalized_by: string | null;
  finalized_at: string | null;
  created_at: string;
  updated_at: string;
}

// --- Version Management ---
export interface VersionBase {
  version_id: string;
  major_no: number;
  minor_no: number;
  change_type: string | null;
  change_summary: string | null;
  created_by: string | null;
  created_at: string;
}

export interface FMEAVersion extends VersionBase {
  fmea_id: string;
}

export interface FMEAVersionDetail extends FMEAVersion {
  snapshot: GraphData;
  sha256_hash: string;
}

export interface CPVersion extends VersionBase {
  cp_id: string;
  source_fmea_version_id: string | null;
}

export interface CPVersionHeader {
  document_no: string | null;
  title: string | null;
  fmea_ref_id: string | null;
  product_line_code: string | null;
  status: string | null;
  phase: string | null;
  part_no: string | null;
  part_name: string | null;
  contact_info: string | null;
  drawing_rev: string | null;
  org_factory: string | null;
  core_group: string | null;
}

export interface CPVersionItem extends ControlPlanItem {
  msa_study_id?: string | null;
  msa_result_id?: string | null;
}

export interface CPVersionDetail extends CPVersion {
  header_snapshot: CPVersionHeader;
  items_snapshot: CPVersionItem[];
  sha256_hash: string;
}

export interface RollbackResponse {
  version_id: string;
  major_no: number;
  minor_no: number;
  change_type: string | null;
  change_summary: string | null;
  created_at: string;
}

export interface VersionListResponse<T> {
  items: T[];
  total: number;
  page: number;
  page_size: number;
}

export interface NodeChange {
  node_id: string;
  node_name: string;
  field: string;
  old_value: string;
  new_value: string;
}

export interface ModifiedNode {
  node_id: string;
  node_name: string;
  changes: NodeChange[];
  impact_chain: string[];
}

export interface FMEADiffResult {
  added_nodes: GraphNode[];
  deleted_nodes: GraphNode[];
  modified_nodes: ModifiedNode[];
}

export interface CPItemChange {
  item_id: string;
  step_no: string;
  field: string;
  old_value: string;
  new_value: string;
}

export interface CPItemDiff {
  item_id: string;
  step_no: string;
  diff_type: "added" | "deleted" | "modified";
  changes?: CPItemChange[];
}

export interface CPDiffResult {
  added_items: ControlPlanItem[];
  deleted_items: ControlPlanItem[];
  modified_items: CPItemDiff[];
}

export interface DiffSummary {
  added_count: number;
  deleted_count: number;
  modified_count: number;
}

export interface FMEACompareResponse {
  diff: FMEADiffResult;
  summary: DiffSummary;
}

export interface CPCompareResponse {
  diff: CPDiffResult;
  summary: DiffSummary;
}

export interface VerifyResponse {
  is_valid: boolean;
  warnings: string[];
}

export interface SyncPreviewIssue {
  code: string;
  message: string;
  blocking?: boolean;
  [key: string]: unknown;
}

export interface SyncPreviewItem {
  item_id: string | null;
  candidate_key: string;
  source_ref: Record<string, unknown>;
  base_value: Record<string, string | null> | null;
  diff_fields: string[];
  issues: SyncPreviewIssue[];
  conflicts: SyncPreviewIssue[];
  applicable: boolean;
  source_fmea_node_id: string;
  step_no: string | null;
  action: "add" | "sync" | "delete";
  current_value: Record<string, string | null> | null;
  fmea_new_value: Record<string, string | null> | null;
  fmea_previous_value?: Record<string, string | null> | null;
  merged_value: Record<string, string | null> | null;
}

export interface SyncPreviewResponse {
  source_fmea_version_id: string;
  expected_lock_version: number;
  preview_digest: string;
  mapping_version: number;
  issues: SyncPreviewIssue[];
  fmea_version_id: string;
  fmea_version: string;
  lock_version: number;
  items: SyncPreviewItem[];
  summary: {
    add_count: number;
    update_count: number;
    delete_count: number;
  };
}

export interface SyncFromFMEARequest {
  source_fmea_version_id: string;
  expected_lock_version: number;
  preview_digest: string;
  selected_candidate_keys: string[];
}

export interface PPAPSubmission {
  submission_id: string;
  factory_id: string;
  ppap_no: string;
  supplier_id: string;
  supplier_name: string | null;
  supplier_no: string | null;
  part_no: string;
  part_name: string;
  submission_level: number;
  submission_date: string | null;
  customer_name: string | null;
  submission_direction: 'outbound' | 'inbound' | null;
  drawing_revision: string | null;
  trial_batch_no: string | null;
  customer_requirement_version: string | null;
  manufacturing_site?: string | null;
  manufacturing_scope?: { process?: string; tool?: string; cavities?: string[] } | null;
  submission_reason?: string | null;
  product_line_code: string | null;
  status: 'draft' | 'under_review' | 'approved' | 'rejected';
  revision: number;
  rejection_reason: string | null;
  approved_by: string | null;
  approved_at: string | null;
  notes: string | null;
  created_by: string;
  created_at: string;
  updated_at: string;
  elements: PPAPElement[];
  customer_submission?: { receipt_no: string } | null;
  customer_decision?: { status: "not_submitted" | "approved" | "interim_approved" | "rejected"; receipt_no?: string } | null;
  revision_history?: { revision: number; rejection_reason: string | null; elements: PPAPElement[] }[];
}

export interface PPAPElement {
  element_id: string;
  submission_id: string;
  element_no: number;
  element_name: string;
  required: boolean;
  status: 'pending' | 'in_review' | 'approved' | 'not_applicable';
  reviewed_by: string | null;
  reviewed_at: string | null;
  file_url: string | null;
  disposition: 'submit' | 'retain' | 'not_applicable' | null;
  source_version: string | null;
  evidence_filename: string | null;
  evidence_revision: number | null;
  notes: string | null;
  sort_order: number;
}

export interface PPAPListResponse {
  items: PPAPSubmission[];
  total: number;
  page: number;
  page_size: number;
}

export interface PPAPCreate {
  supplier_id: string;
  part_no: string;
  part_name: string;
  submission_level: number;
  submission_date?: string;
  customer_name?: string;
  submission_direction?: 'outbound' | 'inbound';
  drawing_revision?: string;
  trial_batch_no?: string;
  customer_requirement_version?: string;
  manufacturing_site?: string;
  manufacturing_scope?: { process: string; tool: string; cavities: string[] };
  submission_reason?: string;
  product_line_code?: string;
  notes?: string;
}

export interface PPAPElementUpdate {
  status?: 'pending' | 'in_review' | 'approved' | 'not_applicable';
  notes?: string | null;
  file_url?: string | null;
  disposition?: PPAPElement["disposition"];
  source_version?: string | null;
}

export interface PPAPTransitionRequest {
  action: 'submit' | 'approve' | 'reject' | 'resubmit' | 'register_customer_submission' | 'register_customer_decision';
  rejection_reason?: string;
  customer_decision?: PPAPCustomerRecord;
}

export interface PPAPCustomerRecord {
  revision: number;
  customer_name: string | null;
  part_no: string;
  drawing_revision: string | null;
  manufacturing_site: string | null | undefined;
  receipt_no: string;
  decided_at: string;
  receipt_reference: string;
  status?: "approved" | "interim_approved" | "rejected";
  production_scope?: string;
  batch_no?: string;
  quantity_limit?: number;
  expires_at?: string;
}

export interface IqcInspection {
  inspection_id: string;
  inspection_no: string;
  supplier_id: string;
  part_no: string | null;
  part_name: string | null;
  lot_no: string | null;
  lot_qty: number | null;
  sample_qty: number | null;
  inspection_result: 'pending' | 'accepted' | 'rejected' | 'concession';
  defect_qty: number;
  defect_description: string | null;
  linked_capa_id: string | null;
  inspection_date: string | null;
  inspected_by: string | null;
}

export interface SCARReplyVersion {
  version: number;
  content: string;
  provenance: 'historical_text' | 'recorded_text' | 'manual_record';
  replaces_reply_version: number | null;
  recorded_by: string | null;
  recorded_by_name: string | null;
  recorded_at: string | null;
  manufacturing_site: string | null;
  supplier_responder: string | null;
  received_at: string | null;
  channel: string | null;
  source_message_id: string | null;
  evidence_refs: (string | { source_inspection_id: string; lot_no: string; file: string })[];
  review_feedback: {
    reason: string;
    resubmission_due_at: string;
    responsible_user_id: string;
    responsible_user_name: string;
    reviewed_by: string;
    reviewed_at: string;
  } | null;
}

export interface SCARVerificationCriteria {
  start_on: string;
  end_on: string;
  manufacturing_site: string;
  part_no: string;
  part_revision: string;
  distinct_lot_count: number;
  samples_per_lot: number;
  max_out_of_spec_per_lot: number;
  requires_first_article: boolean;
}

export interface SCARVerificationPlan extends SCARVerificationCriteria {
  version: number;
  reply_version: number;
  approved_by: string;
  approved_at: string;
  reason: string | null;
  original_inspection_id: string;
  original_lot: string;
  data_source: 'iqc';
}

export interface SCARVerificationBatchInput {
  inspection_id: string;
  manufacturing_site: string;
  part_revision: string;
  traceability_reference: string;
  first_article_item_id?: string;
}

export interface SCAREffectiveness {
  reply_version: number;
  plan_version: number;
  result: 'passed' | 'failed';
  verified_by: string;
  verified_at: string;
  reason: string | null;
  follow_up_required: boolean;
  batches: (SCARVerificationBatchInput & {
    inspection_no: string;
    lot_no: string;
    inspected_on: string;
    judged_by: string;
    judged_at: string;
    inspection_result: 'accepted' | 'rejected';
    sample_quantity: number;
    out_of_spec_quantity: number;
    first_article: {
      item_id: string; item_name: string; passed: boolean;
      measurements: { measurement_id: string; sequence_no: number; measured_value: number | null; attribute_result: string | null }[];
    } | null;
    scope_source: 'reviewer_confirmed';
  })[];
}

export type SCARStage = 'containment' | 'corrective_plan' | 'effectiveness';
export type SCARDeadlines = Record<SCARStage, string>;

export interface SCARDeadlineChange {
  stage: SCARStage;
  old_due_at: string;
  new_due_at: string;
  reason: string;
}

export type SCARStockPosition = 'supplier_stock' | 'in_transit' | 'receiving_stock' | 'already_used';
export type SCARContainmentOutcome = 'stopped' | 'held' | 'sorted' | 'conforming' | 'returned' | 'scrapped' | 'reworked';

export interface SCARContainmentSubmission {
  source_inspection_id: string;
  lot_no: string;
  affected_positions: Record<SCARStockPosition, number | null>;
  dispositions: {
    position: SCARStockPosition;
    result: SCARContainmentOutcome;
    quantity: number;
    reference?: string | null;
  }[];
  executed_at?: string | null;
  responsible_person?: string | null;
  evidence_refs: string[];
}

export interface SCARContainmentRecord extends SCARContainmentSubmission {
  version: number;
  reply_version: number;
  source_inspection_no: string;
  source_received_quantity: number | null;
  recorded_at: string;
  recorded_by: string;
  recorded_by_name?: string | null;
  confirmed_iqc_dispositions: {
    disposition_id: string;
    receipt_reference: string;
    reference: string;
    quantity: number;
    confirmed_at: string;
  }[];
  pending_checks: string[];
  complete: boolean;
}

export interface SCARCorrectiveSubmission {
  causes: { cause_id: string; kind: 'occurrence' | 'escape'; statement: string; evidence_refs: string[] }[];
  actions: {
    cause_id: string;
    description: string;
    owner_id: string;
    completed_on: string;
    manufacturing_site: string;
    evidence_reference: string;
    document_decision: 'approved_update' | 'no_update_required';
    document_reference: string;
    document_revision?: string;
    document_approval_reference?: string;
  }[];
  similar_scope_review: string;
}

export interface SCARCorrectiveReview extends SCARCorrectiveSubmission {
  version: number;
  reply_version: number;
  reviewed_by_name: string;
  reviewed_at: string;
}

export interface SCARClosure {
  version: number;
  signed_by_name?: string;
  signed_at?: string | null;
  closed_date?: string;
  resolution_summary: string;
  monitoring_plan?: string | null;
}

export type SCARDeliveryState = "sent" | "failed" | "unknown" | "received" | "manual_handover";

export interface SCARIssuedVersion {
  version: number;
  recipient: { email: string };
  recipient_name: string;
  owner_id: string;
  owner_name: string;
  issued_at: string;
}

export interface SCARContentRevision {
  version: number;
  description: string;
  revision_reason?: string | null;
  origin: "legacy_snapshot" | "approved_correction";
}

export interface SupplierSCAR {
  scar_id: string;
  scar_no: string;
  supplier_id: string;
  supplier_name?: string;
  supplier_no?: string;
  source_type: 'iqc' | 'complaint' | 'rma' | 'manual' | 'capa' | 'risk_alert' | 'audit_finding';
  source_id?: string;
  description: string;
  product_line_code?: string;
  requested_action?: string;
  supplier_response?: string;
  reply_versions?: SCARReplyVersion[];
  verification_plan?: SCARVerificationPlan | null;
  verification_plan_history?: SCARVerificationPlan[];
  effectiveness?: SCAREffectiveness | null;
  effectiveness_history?: SCAREffectiveness[];
  status: 'draft' | 'pending_approval' | 'open' | 'in_progress' | 'responded' | 'verified' | 'closed';
  factory_id?: string;
  manufacturing_site?: string | null;
  part_no?: string | null;
  part_revision?: string | null;
  process_scope?: string | null;
  sources?: { type: string; id: string }[];
  pending_checks?: string[];
  lot_numbers?: string[];
  evidence_refs?: string[];
  supplier_contact_email?: string | null;
  supplier_contact_name?: string | null;
  drafted_by?: string | null;
  draft_submissions?: {
    submitted_by: string; submitted_at: string; approver_id: string; returned_at?: string | null; return_reason?: string | null;
  }[];
  issued_versions?: (SCARIssuedVersion | SCARContentRevision)[];
  deliveries?: { version: number; state: SCARDeliveryState; reference: string; received_at?: string | null; retry_allowed?: boolean }[];
  stage_receipts?: { stage: SCARStage; reply_version: number; received_at: string; has_evidence: boolean }[];
  containment?: SCARContainmentRecord | null;
  containment_history?: SCARContainmentRecord[];
  corrective_review?: SCARCorrectiveReview | null;
  corrective_review_history?: SCARCorrectiveReview[];
  closure?: SCARClosure | null;
  closure_history?: SCARClosure[];
  reopen_reason?: string | null;
  milestones?: {
    name: SCARStage;
    due_at: string;
    received_at: string | null;
    submission_status: 'awaiting' | 'on_time' | 'late';
    overdue: boolean;
    evidence_pending: boolean;
    reply_version: number | null;
    source_message_id: string | null;
  }[];
  deadline_change_history?: (SCARDeadlineChange & { approved_at: string; approved_by: string })[];
  capa_ref_id?: string;
  resolution_summary?: string;
  issued_by?: string;
  issued_date?: string;
  due_date?: string;
  closed_date?: string;
  created_at: string;
  updated_at: string;
}

export interface AuditChecklistTemplate {
  template_id: string;
  name: string;
  audit_type: 'system' | 'process' | 'product';
  items: AuditChecklistItem[];
  is_default: boolean;
  created_by: string | null;
  created_at: string;
}

// ─── IQC Types ───

export interface IqcMaterial {
  material_id: string;
  part_no: string;
  part_name: string;
  part_spec: string | null;
  material_type: string;
  default_aql: number | null;
  default_inspection_level: string | null;
  unit: string | null;
  product_line_code: string;
  status: string;
  created_by: string;
  created_at: string;
  updated_at: string;
}

export interface IqcTemplateItem {
  item_id: string;
  template_id: string;
  sort_order: number;
  category: string;
  item_name: string;
  inspection_method: string | null;
  inspect_type: string;
  spec_upper: number | null;
  spec_lower: number | null;
  target_value: number | null;
  unit: string | null;
  sample_size: number | null;
  aql_level: number | null;
}

export interface IqcInspectionTemplate {
  template_id: string;
  template_name: string;
  material_id: string;
  version: number;
  is_active: boolean;
  items: IqcTemplateItem[];
  created_by: string;
  created_at: string;
  updated_at: string;
}

export interface IqcItemMeasurement {
  measurement_id: string;
  item_id: string;
  sequence_no: number;
  measured_value: number | null;
  attribute_result: string | null;
  remark: string | null;
  sample_id?: string | null;
  position?: string | null;
  defects?: { code: string }[];
  unit?: string | null;
  normalized_value?: number | null;
  normalized_unit?: string | null;
  gauge_id?: string | null;
  calibration_reference?: string | null;
  msa_certificate_id?: string | null;
}

export interface IqcInspectionItem {
  item_id: string;
  inspection_id: string;
  template_item_id: string | null;
  sort_order: number;
  category: string;
  item_name: string;
  inspect_type: string;
  spec_unit?: string | null;
  spec_upper: number | null;
  spec_lower: number | null;
  target_value: number | null;
  sample_size: number | null;
  accept_no: number | null;
  reject_no: number | null;
  defect_qty: number;
  result: string;
  remark: string | null;
  measurements: IqcItemMeasurement[];
}

export interface IqcInspection {
  inspection_id: string;
  inspection_no: string;
  supplier_id: string;
  inspection_mode: string;
  material_id: string | null;
  template_id: string | null;
  part_no: string | null;
  part_name: string | null;
  part_revision?: string | null;
  lot_no: string | null;
  lot_qty: number | null;
  sample_qty: number | null;
  aql_level: string | null;
  inspection_level: string | null;
  sampling_standard: string | null;
  code_letter: string | null;
  accept_number: number | null;
  reject_number: number | null;
  inspection_result: 'pending' | 'accepted' | 'rejected' | 'concession';
  defect_qty: number;
  defect_description: string | null;
  status: string;
  re_inspection: boolean;
  parent_inspection_id: string | null;
  product_line_code: string | null;
  linked_capa_id: string | null;
  linked_scar_id: string | null;
  judged_by: string | null;
  judged_at: string | null;
  inspection_date: string | null;
  inspected_by: string | null;
  has_safety_defect?: boolean;
  previous_exception_id?: string | null;
  receipt_source?: {
    purchase_order_no: string;
    purchase_order_line: string;
    receipt_no: string;
    receipt_line: string;
    supplier_site: string | null;
    verification_status: "verified" | "pending_verification";
    verification_issues: string[];
  } | null;
  inspection_plan?: {
    template_version: number;
    part_revision: string | null;
    product_line_code: string | null;
    approved_reference: string;
  } | null;
  sampling_plan?: AqlPlan | null;
  items: IqcInspectionItem[];
  created_at: string;
  updated_at: string;
}

export interface AqlPlan {
  code_letter: string;
  resolved_code_letter: string;
  sample_size: number;
  accept_number: number;
  reject_number: number;
  aql_level: number;
  inspection_level: string;
  full_inspection: boolean;
  inspection_regime: "normal" | "tightened" | "reduced";
  sampling_standard: string;
  table: string;
}

export interface IqcReinspectionRequest {
  reason: string;
  source_lot_no: string;
  lot_no: string;
  quantity: number;
  scrapped_quantity: number;
  evidence_reference: string;
}

export interface IqcReleaseState {
  release_id: string;
  state: "pending_confirmation" | "released" | "superseded";
  execution_mode: "local" | "erp";
  connection_id: string | null;
  requested_quantity: number;
  released_quantity: number;
  available_quantity: number;
  executed_at: string | null;
  receipt_reference: string | null;
}

export interface IqcDispositionState {
  disposition_id: string;
  state: "pending_confirmation" | "executed";
  type: "return" | "scrap" | "sort" | "rework";
  quantity: number;
  executed_quantity: number;
  reference: string;
}

export interface IqcInventoryContainment {
  state: "held" | "pending_confirmation" | "unverified" | "released" | "disposed";
  quantity: number | null;
  available_quantity: number;
  location_code: string | null;
  container_ids: string[];
  shipment_numbers: string[];
  work_order_numbers: string[];
}

export interface IqcConcessionRequest {
  reason: string;
  risk_assessment: string;
  purpose: string;
  part_revision: string;
  lot_no: string;
  approved_quantity: number;
  valid_until: string;
  marking_reference: string;
  customer_approval_required: boolean;
  customer_approval_status: "approved" | "not_required";
  customer_approval_reference?: string;
  customer_reference?: string;
}

export interface IqcConcessionState extends IqcConcessionRequest {
  authorization_id: string;
  approved_by: string;
  approved_at: string;
  released_quantity: number;
  remaining_quantity: number;
}

export interface IqcInspectionDetail extends IqcInspection {
  release: IqcReleaseState | null;
  containment: IqcInventoryContainment;
  dispositions: IqcDispositionState[];
  concession: IqcConcessionState | null;
  release_review_required: boolean;
  investigation_available?: boolean;
}

export interface IqcAmendmentRequest {
  change: { sample_defect_qty: { before: number; after: number } };
  reason: string;
  evidence_ref: string;
  affected_lot: string;
  expected_revision: number;
}

export interface IqcImpactReview {
  task_id: string;
  owner_id: string;
  status: "open";
  release_references: string[];
  pending_release_ids: string[];
  disposition_references: string[];
  shipment_numbers: string[];
  work_order_numbers: string[];
  scar_ids: string[];
}

export interface IqcHistoryEvent {
  type: "judgment" | "reinspection" | "hold" | "release_request" | "inventory_release" | "concession"
    | "disposition" | "disposition_receipt" | "inventory_receipt" | "customer_notice" | "amendment";
  inspection_id: string;
  inspection_no: string;
  actor_id: string | null;
  actor_name: string | null;
  occurred_at: string | null;
  evidence: string;
  result: IqcInspection["inspection_result"] | null;
  quantity: number | null;
  receipt_status: "succeeded" | "failed" | "timeout" | null;
  change: IqcAmendmentRequest["change"] | null;
  reason: string | null;
  impact_review: IqcImpactReview | null;
}

export interface IqcInspectionHistory {
  original_decision: IqcHistoryEvent | null;
  events: IqcHistoryEvent[];
  amendment_revision: number;
  sample_defect_qty: number;
  sample_qty: number | null;
  can_amend: boolean;
}

export interface IqcStats {
  total_inspections: number;
  accepted_count: number;
  rejected_count: number;
  concession_count: number;
  acceptance_rate: number;
  rejection_rate: number;
}

// ─── Customer Quality Types ───

export interface CustomerAttachment {
  file_name: string;
  file_url: string;
  uploaded_at: string;
  uploaded_by: string;
  category: string;
}

export interface Customer {
  customer_id: string;
  customer_code: string;
  name: string;
  segment: string | null;
  contact_name: string | null;
  contact_email: string | null;
  contact_phone: string | null;
  csr_list: Record<string, unknown>[] | null;
  ppm_target: number | null;
  annual_shipment_qty: number | null;
  notes: string | null;
  created_by: string | null;
  created_at: string;
  updated_at: string;
}

export interface CustomerListResponse {
  items: Customer[];
  total: number;
  page: number;
  page_size: number;
}

export interface CustomerSummary {
  customer_id: string;
  customer_code: string;
  name: string;
  segment: string | null;
  complaint_count: number;
  open_complaint_count: number;
  overdue_count: number;
  open_fatal_count: number;
  rma_count: number;
  independent_rma_qty: number;
  impact_qty: number;
  ppm: number | null;
  ppm_unavailable_reason?: string | null;
  ppm_target: number | null;
  risk_light: "red" | "yellow" | "green";
}

export interface CustomerComplaint {
  complaint_id: string;
  complaint_no: string;
  product_line_code: string;
  customer_id: string;
  product_id: string | null;
  batch_no: string | null;
  serial_number: string | null;
  category: "safety" | "function" | "appearance" | "delivery";
  severity: "致命" | "严重" | "一般" | "轻微";
  defect_desc: string;
  impact_qty: number;
  occurred_date: string | null;
  received_date: string;
  due_date: string | null;
  status: "open" | "investigating" | "responded" | "closed" | "cancelled";
  fmea_ref_id: string | null;
  capa_ref_id: string | null;
  has_rma: boolean;
  preliminary_response: string | null;
  root_cause: string | null;
  corrective_action: string | null;
  attachments: CustomerAttachment[] | null;
  assignee_id: string | null;
  supplier_responsibility: boolean;
  scar_ref_id: string | null;
  supplier_id: string | null;
  created_by: string | null;
  created_at: string;
  updated_at: string;
  closed_at: string | null;
}

export type ComplaintDeliveryStatus = "draft" | "sent" | "delivered" | "returned_mail" | "delivery_unknown";

export interface ComplaintDelivery {
  delivery_status: ComplaintDeliveryStatus;
  delivery_reference?: string;
  delivered_at?: string;
}

export interface ComplaintReplyInput extends ComplaintDelivery {
  stage: "acknowledgement" | "preliminary" | "final";
  text: string;
  report_reference?: string;
  recipient_customer_id: string;
}

export interface ComplaintReply extends ComplaintReplyInput {
  reply_id: string;
  version: number;
  recorded_by: string;
  recorded_at: string;
  approval_by: string | null;
}

export interface ComplaintEvidenceInput {
  kind: "disposition" | "corrective_evidence" | "customer_confirmation";
  status: "completed" | "verified" | "not_required" | "accepted" | "rejected";
  reference: string;
  reason: string;
  reply_version?: number;
}

export interface ComplaintEvidence extends ComplaintEvidenceInput {
  evidence_id: string;
  recorded_by: string;
  recorded_at: string;
}

export interface ComplaintCloseInput {
  final_reply: ComplaintDelivery & { version: number };
  disposition: { status: "completed" | "not_required"; references: string[] };
  corrective_evidence: { status: "verified" | "not_required"; reference: string };
  customer_confirmation?: { status: "accepted" | "not_required"; reference?: string; reply_version?: number };
  closure_basis: string;
}

export interface CustomerComplaintDetail extends CustomerComplaint {
  customer_site?: string | null;
  customer_case_no?: string | null;
  product_revision?: string | null;
  received_at?: string | null;
  sources: { channel: string; reference: string; recorded_at: string }[];
  duplicate_review?: { status: "pending"; candidate_ids: string[] } | null;
  reply_history: ComplaintReply[];
  closure_evidence: ComplaintEvidence[];
  closure_history: (ComplaintCloseInput & { closed_by: string; closed_at: string })[];
  customer_confirmation_required: boolean;
  customer_confirmation_policy?: string | null;
  reported_quantity: number | null;
  confirmed_quantity: number | null;
  confirmed_serial_numbers: string[];
  confirmation_evidence_ref: string | null;
  confirmation_origin: "incoming" | "field" | null;
  confirmed_shipment_ids: Record<string, string>;
  affected_scope: { customer_shipments: Array<{
    shipment_id: string; shipment_date: string; quantity: number; destination: string | null;
  }> };
  prior_complaint_id: string | null;
  previous_closures: { closed_at: string }[];
  reopenings: { customer_evidence_ref: string; new_serial_numbers: string[]; reason: string; reopened_at: string }[];
  reply_schedule: {
    factory_timezone: string;
    deadlines: Record<"acknowledge" | "preliminary" | "final", string>;
  } | null;
  shipment_notices: Array<{
    notice_id: string; notice_version: number; delivery_reference: string; delivery_status: string;
    affected_quantity: number; requires_follow_up: boolean;
  }>;
}

export interface ComplaintListResponse {
  items: CustomerComplaint[];
  total: number;
  page: number;
  page_size: number;
}

export interface RMARecord {
  rma_id: string;
  rma_no: string;
  product_line_code: string;
  customer_id: string;
  complaint_id: string | null;
  product_id: string | null;
  batch_no: string | null;
  serial_number: string | null;
  return_qty: number;
  defect_type: string;
  responsibility: "supplier" | "internal" | "transport" | "customer_misuse" | "unknown" | null;
  analysis_result: string | null;
  corrective_action: string | null;
  status: "open" | "analysis" | "action_pending" | "closed" | "cancelled";
  fmea_ref_id: string | null;
  capa_ref_id: string | null;
  scar_ref_id: string | null;
  attachments: CustomerAttachment[] | null;
  assignee_id: string | null;
  tracking_number: string | null;
  received_date: string | null;
  closed_at: string | null;
  created_by: string | null;
  created_at: string;
  updated_at: string;
}

export interface RMAAuthorizationInput {
  method: "physical_return" | "samples_only" | "documents_only";
  reason: string;
  authorized_qty: number;
  serial_numbers: string[];
  receiving_address?: string;
  valid_from?: string;
  valid_until: string;
}

export interface RMAReceiptInput {
  receipt_reference: string;
  tracking_number: string;
  received_at: string;
  quantity: number;
  serial_numbers: string[];
  batch_no?: string;
  receiving_address?: string;
  warehouse_location: string;
  package_damaged?: boolean;
}

export interface RMADetail extends RMARecord {
  requested_qty: number;
  product_revision: string | null;
  authorization: (RMAAuthorizationInput & { approved_by: string; approved_at: string }) | null;
  received_qty: number | null;
  accepted_received_qty: number | null;
  units: Array<{ serial_number: string; location: string | null; quarantine_label: string | null }>;
  receipts: Array<RMAReceiptInput & {
    receipt_id: string;
    received_by: string;
    accepted_qty: number;
    exception_reason: string | null;
  }>;
  inventory: {
    quarantined_qty: number | null;
    pending_confirmation_qty: number;
    available_qty: number;
  };
  quarantine_requests: Array<{
    execution_reference: string;
    execution_mode: "manual" | "integrated";
    acknowledgements: Array<{ status: string }>;
  }>;
  lab_transfers: Array<{ reference: string; destination: string; serial_numbers: string[] }>;
  analysis_records: Array<{
    analysis_id: string; version: number; outcome: string; evidence_reference: string; follow_up: string;
    deliveries: Array<{ audience: string; receipt_reference: string }>;
  }>;
  responsibility_decisions: Array<{
    decision_id: string; responsibility: string; evidence_reference: string; supersedes_decision_id: string | null;
    serial_numbers: string[];
  }>;
  disposition_approvals: Array<{
    decision_reference: string; method: string; serial_numbers: string[];
  }>;
  dispositions: Array<{ execution_reference: string; method: string; quantity: number; serial_numbers: string[] }>;
  disposed_qty: number;
  compensated_qty: number;
  closure: { conclusion: string; receipt_references: string[]; disposition_references: string[] } | null;
}

export interface RMARecordListResponse {
  items: RMARecord[];
  total: number;
  page: number;
  page_size: number;
}

export interface CustomerQualityDashboard {
  kpi: {
    complaint_count: number;
    open_complaint_count: number;
    overdue_count: number;
    rma_count: number;
    return_qty: number;
    independent_rma_qty: number;
    impact_qty: number;
  };
  customers: CustomerSummary[];
  trend: { period: string; complaints: number; rma: number; rma_qty: number }[];
  complaints_by_status: Record<string, number>;
  complaints_by_severity: Record<string, number>;
  rma_by_status: Record<string, number>;
  rma_by_responsibility: Record<string, number>;
  // Enhanced fields
  spc_cpks: { product_line_code: string; cpk: number | null; ppk: number | null; last_updated: string | null }[];
  warranty_total: number;
  avg_satisfaction: number | null;
  audit_summary: { completed_count: number; finding_count: number; last_audit_date: string | null } | null;
}

// ─── Supplier Quality Dashboard ───

export interface SupplierReceiptMetrics {
  received_qty?: number | null;
  confirmed_nonconforming_qty?: number | null;
  sample_qty?: number | null;
  sample_nonconformance_rate?: number | null;
}

export interface QualityKPI extends SupplierReceiptMetrics {
  total_suppliers: number;
  overall_ppm: number | null;
  batch_acceptance_rate: number | null;
  open_scar_count: number;
}

export interface PPMTrendPoint {
  month: string;
  ppm: number | null;
}

export interface GradeDistribution {
  A: number;
  B: number;
  C: number;
  D: number;
}

export interface SupplierRankingItem extends SupplierReceiptMetrics {
  supplier_id: string;
  supplier_no: string;
  name: string;
  grade: string;
  ppm: number | null;
  batch_acceptance_rate: number | null;
  delivery_rate: number | null;
  due_lines?: number;
  on_time_lines?: number | null;
  open_scar_count: number;
}

export interface QualityDashboardResponse {
  kpi: QualityKPI;
  ppm_trend: PPMTrendPoint[];
  grade_distribution: GradeDistribution;
  ranking: SupplierRankingItem[];
}

export interface SupplierQualityStats extends SupplierReceiptMetrics {
  grade: string;
  total_score: number;
  quality_score: number;
  delivery_score: number;
  delivery_rate?: number | null;
  service_score: number;
  ppm: number | null;
  batch_acceptance_rate: number | null;
  total_inspections: number;
  accepted_count: number;
  scar_count: number;
  open_scar_count: number;
}

export interface SupplierQualityDetailResponse {
  supplier: Supplier;
  stats: SupplierQualityStats;
  ppm_trend: PPMTrendPoint[];
  acceptance_trend: { month: string; rate: number | null }[];
  receipts?: {
    source_inspection_id: string; inspection_no: string; part_no: string | null; lot_no: string | null;
    inspection_date: string; received_quantity: number | null; sample_qty: number | null;
    sample_defect_quantity: number | null; confirmed_defect_quantity: number | null;
    sample_defect_rate: number | null; outcome: "accepted" | "rejected" | "concession" | "pending"; amended: boolean;
  }[];
  delivery_lines?: {
    source_po_id: string; po_number: string; line_number: string; due_date: string; actual_delivery_date: string | null;
    required_quantity: number | null; received_quantity: number | null; status: string;
  }[];
}

export interface SupplierCompareItem {
  supplier_id: string;
  name: string;
  supplier_no: string;
  grade: string;
  ppm: number | null;
  batch_acceptance_rate: number | null;
  delivery_rate: number | null;
  open_scar_count: number;
  quality_score: number;
  delivery_score: number;
  service_score: number;
}

export interface SupplierCompareResponse {
  suppliers: SupplierCompareItem[];
  ppm_trends: Record<string, PPMTrendPoint[]>;
}

export type SCARListResponse = PaginatedResponse<SupplierSCAR>;

export interface SCARCreate {
  supplier_id: string;
  source_type: 'iqc' | 'complaint' | 'rma' | 'manual' | 'audit_finding';
  source_id?: string;
  description: string;
  product_line_code?: string;
  requested_action?: string;
  due_date?: string;
  manufacturing_site?: string;
  part_no?: string;
  part_revision?: string;
  process_scope?: string;
  evidence_refs?: string[];
}

export interface SCARUpdate {
  description?: string;
  requested_action?: string;
  due_date?: string;
  manufacturing_site?: string;
  part_revision?: string;
  evidence_refs?: string[];
  deadline_change?: SCARDeadlineChange;
  revision_reason?: string;
}

export interface SCARTransitionRequest {
  action: 'submit' | 'return_draft' | 'issue' | 'start' | 'respond' | 'record_containment_supplement' | 'record_effectiveness_submission' | 'approve_verification_plan' | 'record_corrective_review' | 'verify' | 'reject' | 'close' | 'reopen';
  supplier_response?: string;
  resolution_summary?: string;
  reply_version?: number;
  replaces_reply_version?: number;
  manufacturing_site?: string;
  supplier_responder?: string;
  received_at?: string;
  channel?: string;
  source_message_id?: string;
  evidence_refs?: string[];
  reason?: string;
  resubmission_due_at?: string;
  responsible_user_id?: string;
  verification_plan?: SCARVerificationCriteria;
  expected_plan_version?: number;
  verification_plan_version?: number;
  verification_batches?: SCARVerificationBatchInput[];
  stage?: SCARStage;
  containment?: SCARContainmentSubmission;
  expected_containment_version?: number;
  corrective_review?: SCARCorrectiveSubmission;
  expected_corrective_review_version?: number;
  monitoring_plan?: string;
  prior_closure_version?: number;
  recipient?: { supplier_id: string; email: string };
  deadlines?: SCARDeadlines;
  owner_id?: string;
  approver_id?: string;
  handed_over_at?: string;
  delivery_reference?: string;
}

export interface SCARLinkCAPARequest {
  capa_ref_id: string;
}

// ─── APQP 项目质量策划 ───

export interface APQPPlanData {
  part_no?: string | null;
  drawing_revision?: string | null;
  manufacturing_site?: string | null;
  customer_requirement_version?: string | null;
  project_owner_id?: string | null;
  gate_zero_required?: boolean | null;
  gate_zero?: Record<string, string> | null;
  checklist?: { version?: string } | null;
  stage_evidence?: Record<string, unknown> | null;
}

export interface APQPReviewCondition {
  name: string;
  owner_id: string;
  due_at: string;
  allowed_work: string[];
  verification_evidence: string;
}

export interface APQPProject extends APQPPlanData {
  project_id: string;
  factory_id: string;
  project_code: string;
  project_name: string;
  product_name: string;
  product_line_code: string;
  customer_name: string | null;
  description: string | null;
  target_sop_date: string | null;
  team_members: { name: string; role: string; department?: string; user_id?: string }[] | null;
  current_phase: number;
  phase_name: string;
  phase_status: string | null;
  project_status: string;
  phase_1_completed_at: string | null;
  phase_2_completed_at: string | null;
  phase_3_completed_at: string | null;
  phase_4_completed_at: string | null;
  phase_5_completed_at: string | null;
  gate_approved_by: string | null;
  gate_approved_by_name: string | null;
  gate_approved_at: string | null;
  gate_comments: string | null;
  gate_history: APQPGateHistoryEntry[] | null;
  review_conditions: (APQPReviewCondition & { condition_id: string; owner_name?: string; phase: number; status: string })[];
  dfmea_id: string | null;
  dfmea_document_no: string | null;
  pfmea_id: string | null;
  pfmea_document_no: string | null;
  control_plan_id: string | null;
  control_plan_document_no: string | null;
  ppap_submission_id: string | null;
  ppap_submission_part_no: string | null;
  ppap_submission_part_name: string | null;
  created_by: string;
  created_by_name: string;
  created_at: string;
  updated_at: string;
}

export interface APQPGateHistoryEntry {
  phase: number;
  action: string;
  user_id: string;
  user_name: string;
  comments: string | null;
  timestamp: string;
  review_id?: string;
  references?: string[];
}

export interface APQPListResponse {
  items: APQPProject[];
  total: number;
  page: number;
  page_size: number;
}

export interface APQPProjectCreate extends APQPPlanData {
  project_name: string;
  product_name: string;
  product_line_code: string;
  customer_name?: string;
  description?: string;
  target_sop_date?: string;
  team_members?: { name: string; role: string; department: string }[];
  dfmea_id?: string;
  pfmea_id?: string;
  control_plan_id?: string;
  ppap_submission_id?: string;
}

export interface APQPProjectUpdate extends APQPPlanData {
  project_name?: string;
  product_name?: string;
  product_line_code?: string;
  customer_name?: string | null;
  description?: string | null;
  target_sop_date?: string | null;
  team_members?: { name: string; role: string; department: string }[] | null;
  dfmea_id?: string | null;
  pfmea_id?: string | null;
  control_plan_id?: string | null;
  ppap_submission_id?: string | null;
}

export interface APQPGateTransition {
  action: "submit_gate" | "approve_gate" | "reject_gate" | "cancel" | "approve_gate_zero" | "resolve_condition";
  comments?: string;
  decision?: "conditional";
  review_conditions?: APQPReviewCondition[];
  condition_id?: string;
}

export interface APQPProjectStats {
  total_projects: number;
  active_count: number;
  pending_approval_count: number;
  completed_count: number;
  cancelled_count: number;
  overdue_count: number;
  phase_distribution: Record<number, number>;
}

export interface CustomerAuditAttachment {
  file_name: string;
  file_url: string;
  file_size?: number;
  file_type?: string;
  uploaded_at?: string;
  uploaded_by?: string;
}

export interface CustomerAuditStats {
  total_customer_audits: number;
  planned: number;
  in_progress: number;
  completed: number;
  open_findings: number;
  major_nc_count: number;
  customer_confirmed_count: number;
  pending_confirmation_count: number;
}

export interface FindingTransitionRequest {
  effectiveness_evidence?: string;
  action: "start_progress" | "close";
  customer_confirmed?: boolean;
  customer_confirmation_date?: string;
  customer_confirmation_attachments?: CustomerAuditAttachment[];
}

export interface CustomerConfirmationRequest {
  confirmation_date: string;
  attachments?: CustomerAuditAttachment[];
  customer_id?: string;
  finding_id?: string;
  evidence_version?: number;
  confirmer_name?: string;
  decision?: "corrective_action_accepted" | "plan_accepted" | "supplement_required" | "report_received" | "final_report_accepted";
  missing_evidence?: string[];
  scope?: string;
  report_version?: number;
  zero_findings?: boolean;
}

// ─── Shipment Records ───

export interface ShipmentRecord {
  shipment_id: string;
  customer_id: string;
  shipment_date: string;
  quantity: number;
  batch_no: string | null;
  destination: string | null;
  notes: string | null;
  product_line_code: string | null;
  created_at: string;
}

// ─── D7 Prevention Recurrence ───

export interface D7Recommendation {
  fmea_id: string | null;
  fmea_document_no: string | null;
  failure_mode_node_id: string;
  failure_mode_name: string | null;
  failure_cause_node_id: string | null;
  failure_cause_name: string | null;
  prevention_control_node_id: string | null;
  prevention_control_name: string | null;
  match_source: "linked" | "keyword" | "rule";
  match_reason: string;
  related_d4_keywords: string[];
  suggested_prevention: string | null;
}

export interface D7RecommendationResponse {
  recommendations: D7Recommendation[];
}

export interface D4Recommendation {
  capture_id?: string;
  stage_index?: number | null;
  failure_cause_node_id: string | null;
  failure_cause_name: string;
  failure_cause_desc: string | null;
  failure_mode_node_id: string | null;
  failure_mode_name: string | null;
  fmea_document_no: string | null;
  fmea_id: string | null;
  match_source:
    | "linked"
    | "keyword"
    | "rule"
    | "fmea_graph"
    | "semantic_search"
    | "historical_capa"
    | "llm"
    | "same_type_product_kb"
    | "lessons_learned"
    | "spc_anomaly"
    | "mes"
    | "iqc"
    | "supplier_history";
  match_reason: string;
  related_d2_keywords: string[];
  confidence: number;
  source_capa_id: string | null;
  source_capa_document_no: string | null;
  source_product_line_code: string | null;
  ap?: string | null;
  severity?: number | null;
  occurrence?: number | null;
  detection?: number | null;
}

export interface StageRun {
  index: number;
  name: string;
  source: string;
  status: "pending" | "running" | "done" | "skipped" | "error" | "blocked";
  hit_count: number;
  summary: string;
  error?: string | null;
  llm_attempted?: number | null;
  llm_succeeded?: number | null;
  llm_failed?: number | null;
}

export interface D4RecommendationResponse {
  stages: StageRun[];
  items: D4Recommendation[];
}

export interface D5ExistingControl {
  capture_id?: string;
  stage_index?: number | null;
  failure_mode_node_id: string | null;
  failure_mode_name: string | null;
  failure_cause_node_id: string | null;
  failure_cause_name: string | null;
  control_node_id: string;
  control_name: string;
  control_type: "prevention" | "detection";
  match_source: string;
  match_reason: string;
  fmea_id: string | null;
  fmea_document_no: string | null;
  ap?: string | null;
  severity?: number | null;
  occurrence?: number | null;
  detection?: number | null;
}

export interface D5GeneralSuggestion {
  capture_id?: string;
  stage_index?: number | null;
  content: string;
  category: string;
  basis: string;
  confidence: number;
  match_reason: string | null;
  match_source: string | null;
  source_capa_id: string | null;
  source_capa_document_no: string | null;
  ap?: string | null;
  severity?: number | null;
  occurrence?: number | null;
  detection?: number | null;
}

export interface D5RecommendationResponse {
  stages: StageRun[];
  existing_controls: D5ExistingControl[];
  general_suggestions: D5GeneralSuggestion[];
}

// --- CAPA AI Draft ---

export type DraftFormat = "structured" | "paragraph";

export interface DraftRequest {
  format: DraftFormat;
  request_id: string;
}

export interface DraftResponse {
  content: string;
  structured_data: Record<string, unknown> | null;
  request_id: string;
  step: string;
}

export interface AIDraftCapabilitiesResponse {
  fmea_impact_enabled?: boolean;
  d4_text_preview_enabled?: boolean;
  ai_draft_enabled: boolean;
  llm_provider: string | null;
}

export interface DraftCapabilitiesResponse {
  available_steps: string[];
  current_step: string;
}

export type {
  WidgetMeta as DashboardWidgetMeta,
  WidgetLayoutItem as DashboardWidgetLayoutItem,
  DashboardLayoutConfig as DashboardWidgetLayoutConfig,
  DashboardWidgetsData as DashboardWidgetData,
  WidgetProps as DashboardWidgetProps,
  WidgetCategory as DashboardWidgetCategory,
  QualityTrendInterpretation,
} from "../components/dashboard/widgets/types";

// --- Lessons Learned ---

export interface LessonsLearnedRequest {
  problem_description?: string;
}

export interface LessonCard {
  id: string;
  title: string;
  summary: string;
  source_type: "fmea" | "capa" | "audit";
  source_document_no: string;
  source_id: string;
  source_product_line: string;
  same_product_line: boolean;
  confidence: number;
  match_reason: string;
  root_cause?: string;
  action?: string;
  severity?: string;
  metadata?: Record<string, unknown>;
}

export interface LessonCategories {
  fmea: LessonCard[];
  capa: LessonCard[];
  audit: LessonCard[];
}

export interface LessonsLearnedResponse {
  highlights: LessonCard[];
  categories: LessonCategories;
  source: string;
  cached: boolean;
}

// ─── IQC AQL Optimization Types ───

export interface AqlProfile {
  profile_id: string;
  supplier_id: string;
  material_id: string;
  base_aql: number;
  current_aql: number;
  min_aql: number | null;
  max_aql: number | null;
  inspection_level: string;
  state: 'normal' | 'tightened' | 'reduced' | 'frozen';
  frozen_until: string | null;
  frozen_reason: string | null;
  effective_from: string;
  approved_by: string | null;
  approved_at: string | null;
  state_changed_at: string | null;
  product_line_code: string;
  created_at: string;
  updated_at: string;
}

export interface AqlRecommendation {
  recommendation_id: string;
  profile_id: string;
  supplier_id: string;
  material_id: string;
  current_aql: number;
  recommended_aql: number;
  direction: 'keep' | 'reduce' | 'tighten' | 'freeze';
  trigger_rules: { rule_id: string; reason: string }[];
  evidence: Record<string, unknown>;
  status: 'pending' | 'forwarded' | 'approved' | 'effective' | 'rejected' | 'expired';
  approval_level: 'engineer' | 'manager';
  engineer_decision: string | null;
  engineer_decided_by: string | null;
  engineer_decided_at: string | null;
  manager_decision: string | null;
  manager_decided_by: string | null;
  manager_decided_at: string | null;
  effective_from: string | null;
  expires_at: string;
  created_at: string;
}

export interface AqlQualitySnapshot {
  snapshot_id: string;
  supplier_id: string;
  material_id: string;
  total_batches: number;
  consecutive_accepted: number;
  consecutive_rejected: number;
  last_30d_batch_count: number;
  last_30d_ppm: number | null;
  last_90d_ppm: number | null;
  open_scar_count: number;
  supplier_rating: string | null;
  has_safety_defect: boolean;
  linked_customer_complaint: boolean;
  calculated_state: string | null;
  snapshot_at: string;
}

export interface AqlConfig {
  config_id: string;
  config_key: string;
  config_value: string;
  value_type: string;
  description: string | null;
  product_line_code: string | null;
  is_editable: boolean;
}

export interface AqlPreviewResult {
  target_state: string;
  recommended_aql: number;
  direction: string;
  trigger_rules: { rule_id: string; reason: string }[];
  evidence: Record<string, unknown>;
}

// ─── Supplier Risk Alert ──────────────────────────────────────────────────────
export interface RuleResultDetail {
  rule_id: string;
  triggered: boolean;
  score: number;
  detail: string;
  category: string;
  critical: boolean;
}

export interface SupplierRiskAlert {
  alert_id: string;
  supplier_id: string;
  supplier_name: string;
  supplier_no: string;
  risk_level: "low" | "medium" | "high" | "critical";
  risk_score: number;
  quality_score: number;
  delivery_score: number;
  compliance_score: number;
  rule_results: RuleResultDetail[];
  alert_type: "initial" | "escalated" | "routine";
  status: "open" | "acknowledged" | "action_taken" | "review_pending" | "ignored" | "closed";
  handled_by: string | null;
  handled_at: string | null;
  handle_note: string | null;
  linked_scar_id: string | null;
  linked_capa_id: string | null;
  snapshot_date: string;
  product_line_code: string | null;
  created_at: string;
  updated_at: string;
  rule_version?: string | null;
  closure_evidence?: { containment: string; affected_lots: string[]; verification: string; follow_up: string } | null;
  notification_deliveries?: { id: string; status: string; channel_type: string; error?: string }[];
}

export interface RiskDashboard {
  high_risk_count: number;
  critical_risk_count: number;
  open_alert_count: number;
  avg_risk_score: number;
  risk_distribution: Record<string, number>;
  supplier_risk_points: Array<{
    supplier_id: string;
    supplier_name: string;
    quality_score: number;
    delivery_score: number;
    compliance_score: number;
    risk_level: string;
    risk_score: number;
  }>;
}

export interface SupplierRiskConfig {
  config_id: string;
  rule_id: string;
  enabled: boolean;
  thresholds: Record<string, unknown>;
  weight: number;
  supplier_id: string | null;
  category: string;
  product_line_code: string | null;
  updated_by: string;
  updated_at: string;
}

export interface NotificationChannel {
  channel_id: string;
  channel_type: "email" | "webhook";
  config: Record<string, unknown>;
  min_risk_level: string;
  enabled: boolean;
  supplier_id: string | null;
  product_line_code: string | null;
  created_by: string;
  created_at: string;
}

// --- Supply Chain Risk Map ---

export interface HeatmapCell {
  key: string;
  value: number | null;
  risk_index: number | null;
  level: string | null;
  diff: number | null;
  source: "risk_evaluation" | "erp_po" | "supplier_evaluation_fallback" | "iqc_inspection" | "missing";
}

export interface HeatmapColumn {
  key: string;
  label: string;
  type: "score" | "percent" | "number" | "count" | "risk";
  polarity: "higher_is_risk" | "lower_is_risk" | "neutral_exposure";
}

export interface HeatmapRow {
  supplier_id: string;
  supplier_name: string;
  cells: HeatmapCell[];
}

export interface HeatmapResponse {
  period: string;
  prev_period: string | null;
  product_line_code: string | null;
  columns: HeatmapColumn[];
  rows: HeatmapRow[];
}

export interface TimelineResponse {
  periods: string[];
  current_period: string;
  supplier_count: number;
}

export interface SupplierDimensionTrend {
  period: string;
  risk_score: number;
  quality_score: number;
  delivery_score: number;
  compliance_score: number;
}

export interface SupplierDetailResponse {
  supplier_id: string;
  supplier_name: string;
  product_line_code: string | null;
  period: string;
  dimensions: Record<string, { raw_value: number | null; risk_index: number | null; polarity: string; source: string }>;
  trend: SupplierDimensionTrend[];
  rule_version?: string | null;
  rule_results?: RuleResultDetail[];
  task_url?: string | null;
}

export interface ComparisonResponse {
  period: string;
  suppliers: Array<{
    supplier_id: string;
    supplier_name: string;
    dimensions: Record<string, { raw_value: number | null; risk_index: number | null; polarity: string; source: string }>;
  }>;
}

export interface SnapshotGenerateResponse {
  snapshot_count: number;
  period: string;
}

export interface RegisterRequest {
  username: string;
  password: string;
  display_name?: string | null;
  email?: string | null;
  role_key: string;
  factory_ids?: string[];
  default_factory_id?: string | null;
  product_line_codes?: string[];
  is_active?: boolean;
}

export interface UserUpdateRequest {
  display_name?: string | null;
  email?: string | null;
  role_key?: string | null;
  is_active?: boolean | null;
  password?: string | null;
  default_factory_id?: string | null;
  factory_ids?: string[] | null;
  product_line_codes?: string[];
  reason?: string;
  expected_version?: string;
}

export interface RoleOption {
  id: string;
  role_key: string;
  name_zh: string;
  name_en: string;
  is_system: boolean;
  is_editable: boolean;
}

export interface AuditLogItem {
  log_id: string;
  table_name: string;
  record_id: string;
  action: string;
  operated_by: string | null;
  ip_address: string | null;
  operated_at: string | null;
  changed_fields: Record<string, unknown> | null;
  old_values: Record<string, unknown> | null;
  new_values: Record<string, unknown> | null;
}

export interface LoginLogItem {
  log_id: string;
  username: string;
  user_id: string | null;
  success: boolean;
  failure_reason: string | null;
  ip_address: string | null;
  occurred_at: string | null;
}

export interface SystemLogItem {
  log_id: string;
  logger_name: string;
  level: string;
  message: string;
  module: string | null;
  traceback: string | null;
  occurred_at: string | null;
}

// --- CAPA D4 verification / adoption / D7 node actions (Spec A) ---
export interface AdoptRequest {
  capture_id?: string;
  d_step: "d4" | "d5";
  adopted_text: string;
  source: string;
  stage_index?: number | null;
  item_ref?: Record<string, unknown> | null;
}
export interface AdoptResponse {
  adoption_id: string;
  d_step: string;
  field_value: string;
}
export type VerificationMethod = "measurement" | "observation" | "reproduction";
export type VerificationConclusion = "pending" | "passed" | "failed";

export interface Verification {
  verification_id: string;
  capa_id: string;
  root_cause_text: string;
  method: VerificationMethod | null;
  result: string | null;
  is_verified: boolean;
  conclusion: VerificationConclusion;
  evidence_attachments: Record<string, unknown>[];
  known_source_origins?: {kind:"fmea";fmea_id:string;cause_node_id:string;factory_id:string;product_line_code:string}[];
  source_proof_issued?: boolean;
  source_ref: Record<string, unknown> | null;
  verified_by: string | null;
  verified_at: string | null;
  created_at: string;
}
export interface VerificationCreate {
  root_cause_text: string;
  method?: VerificationMethod;
  result?: string;
  conclusion?: VerificationConclusion;
  evidence_attachments?: Record<string, unknown>[];
  source_ref?: Record<string, unknown> | null;
  source_declaration?: { declares_complete_coverage: true };
}
export interface VerificationUpdate {
  method?: VerificationMethod;
  result?: string;
  conclusion?: VerificationConclusion;
  evidence_attachments?: Record<string, unknown>[];
  source_ref?: Record<string, unknown> | null;
}
export interface D7NodeAction {
  status: string;
  action_id: string;
  capa_id: string;
  action: "confirmed" | "skipped" | "auto_filled";
  fmea_id: string | null;
  failure_mode_node_id: string;
  failure_cause_node_id: string | null;
  match_source: string;
  prevention_control_node_id: string | null;
  prevention_control_name_before: string | null;
  prevention_control_name_after: string | null;
  reason: string | null;
  acted_by: string;
  acted_at: string;
}
export interface D7NodeActionCreate {
  action: "confirmed" | "skipped";
  fmea_id: string | null;
  failure_mode_node_id: string;
  failure_cause_node_id?: string | null;
  match_source: string;
  reason?: string | null;
}
export interface D7AutoFillRequest {
  fmea_id: string | null;
  failure_mode_node_id: string;
  failure_cause_node_id: string;
  match_source: string;
}
export interface D7AutoFillResponse {
  action_id: string;
  prevention_control_node_id: string;
  prevention_control_name_after: string;
  is_new_control: boolean;
}

// ─── D3 Containment Types ──────────────────────────────────────────────────────

export interface D3ImportRun {
  run_id: string;
  capa_id: string;
  factory_id: string;
  status: "importing" | "completed" | "failed";
  is_current: boolean;
  imported_types: string[];
  analysis_context: Record<string, unknown>;
  started_at: string;
  completed_at: string | null;
  created_at: string;
}

export interface D3ProvenanceEntry {
  source_type: string;
  snapshot_id: string | null;
  record_key: string;
  stage: string;
}

export interface D3ContainmentSnapshot {
  snapshot_id: string;
  run_id: string;
  factory_id: string;
  snapshot_type: "inventory" | "shipment" | "iqc" | "spc";
  payload: Record<string, unknown>[];
  record_count: number;
  imported_at: string;
  created_at: string;
}

export interface D3ImpactReport {
  report_id: string;
  run_id: string;
  factory_id: string;
  is_current: boolean;
  status: "running" | "done" | "failed" | "superseded";
  risk_level: "high" | "medium" | "low" | null;
  risk_floor: "high" | "medium" | "low" | null;
  risk_explanation: string | null;
  batches: Record<string, unknown>[] | null;
  impact_qty: Record<string, unknown> | Record<string, unknown>[] | null;
  customer_impact: Record<string, unknown>[] | null;
  time_window: Record<string, unknown> | null;
  llm_available: boolean;
  model: string | null;
  stage_runs: Record<string, unknown>[] | null;
  prompt_stats: Record<string, unknown> | null;
  error: string | null;
  started_at: string;
  completed_at: string | null;
  generated_by: string;
  generated_at: string;
  created_at: string;
  // Populated by GET when a newer failed/superseded attempt exists alongside the
  // still-valid current report, so the UI can show a "最近一次重试失败" banner.
  latest_attempt_status?: "done" | "failed" | "superseded" | null;
  latest_attempt_error?: string | null;
  source_availability?: { shipment?: "verified" | "verified_zero" | "unavailable" };
  unresolved_sources?: string[];
}

export type D3AdviceType = "recall" | "isolate" | "notify_customer" | "strict_inspection" | "alternative";

export interface D3AiAdvice {
  advice_id: string;
  advice_type: D3AdviceType;
  advice_text: string;
  source_provenance: D3ProvenanceEntry[];
  target_batch_refs: string[] | null;
  adoption_status?: "adopted" | "rejected" | null;
}

export interface D3AdviceAdoption {
  adoption_id: string;
  advice_id: string;
  factory_id: string;
  decision: "adopted" | "rejected";
  adopted_text: string | null;
  advice_type: D3AdviceType;
  source_provenance: D3ProvenanceEntry[];
  decided_by: string;
  decided_at: string;
  created_at: string;
}

export interface D3AdviceResponse {
  advice: D3AiAdvice[];
  status?: "done" | "failed";
  error?: string | null;
  // Populated by GET when a newer failed attempt exists alongside the still-valid
  // current generation, so the UI can show a "最近一次重试失败" banner.
  latest_attempt_status?: "done" | "failed" | null;
  latest_attempt_error?: string | null;
}

export interface D3Execution {
  execution_id: string;
  source: "manual" | "adopted";
  advice_id: string | null;
  generation_id: string | null;
  result_status: "completed" | "in_progress" | "pending" | "failed";
  measure_text: string | null;
  evidence_refs: Record<string, unknown>[];
}

// D3 Request Types

export interface D3ImportRequest {
  snapshot_types?: string[];
}

export interface D3GenerateReportRequest {
  run_id: string;
}

export interface D3GenerateAdviceRequest {
  run_id: string;
}

export interface D3DecideAdviceRequest {
  decision: "adopted" | "rejected";
  adopted_text?: string | null;
}

export interface D3ExecutionCreate {
  source: "manual" | "adopted";
  advice_id?: string | null;
  measure_text: string;
  result_status?: "completed" | "in_progress" | "pending" | "failed";
  evidence_refs?: Record<string, unknown>[];
}

export interface D3ExecutionUpdate {
  result_status?: "completed" | "in_progress" | "pending" | "failed" | null;
  measure_text?: string | null;
  evidence_refs?: Record<string, unknown>[] | null;
}
