/** User-facing DTOs only. Runtime credentials never enter the browser. */
export type TaskStatus = "blocked_capability" | "ready" | "paused" | "completed" | "failed" | "cancelled";
export type RunStatus = "pending" | "active" | "paused" | "stopped" | "completed" | "failed";
export type TaskAction = "pause" | "resume" | "cancel" | "restart";
export type ModelProfile = "model_d4_candidate_v1" | "model_d5_proposal_v1" | "model_d5_proposal_r6_v1";
export type ApprovalMode = "auto" | "manual" | "full";
export interface ModelDeployment {
  profile?: ModelProfile;
  deployment_id: string;
  name: string;
  version: string;
}
export interface ModelChoice extends ModelDeployment { kind: "local" | "cloud"; installation_id?: string; }
export interface TaskWorkflow {
  status: string;
  question: string | null;
  checkpoint_id: string | null;
  delivery?: {
    kind: 'answer' | 'proposal' | 'needs_input' | 'no_result' | 'failed';
    message?: string | null;
  } | null;
}
export interface AgentTask {
  model_deployment?: ModelDeployment | null;
  task_id: string;
  target_capa_id: string;
  factory_id: string;
  preferred_installation_id: string;
  status: TaskStatus;
  approval_mode: ApprovalMode;
  created_at: string;
  updated_at: string;
}
export const evidenceCapabilities = {
  "iqc.read_inspection": { module: "iqc", label: "IQC 检验摘要" },
  "supplier.read_quality": { module: "supplier", label: "供应商质量摘要" },
  "fmea.read_failure_chain": { module: "fmea", label: "PFMEA 失效结构摘要" },
  "cp.read_characteristics": { module: "planning", label: "控制计划特性摘要" },
  "erp.read_receipt": { module: "erp", label: "ERP 已同步收货" },
  "mes.read_production": { module: "mes", label: "MES 已同步工单" },
  "plm.read_revision": { module: "plm", label: "PLM 已同步版本" },
} as const;
export type EvidenceCapability = keyof typeof evidenceCapabilities;
interface TaskCapabilityFields {
  kind: "context";
  required_permission: "VIEW";
  projection: "masked";
  approval_floor: "DIRECT";
  report_id: string;
  factory_id: string;
  product_line_code: string;
}
export type TaskCapability = TaskCapabilityFields & (
  { id: "capa.d4.summary.masked.v1"; module: "capa" }
  | { id: EvidenceCapability; module: (typeof evidenceCapabilities)[EvidenceCapability]["module"]; source_object_ids: string[] }
);

export interface TaskCreate {
  derived_source_scope?:{target_report_id:string;fmea_id:string;cause_node_id:string};
  model_deployment_id?: string;
  report_id: string;
  installation_id: string;
  request_key: string;
  initial_text: string;
  approval_mode?: ApprovalMode;
}
export interface DraftRequest {
  request_id: string;
  task_id: string;
  result_id: string;
  recommendation_index: number;
  approval_mode: ApprovalMode;
  status: "pending" | "saved" | "cancelled";
  proposed_text: string;
  source_digest: string;
  verification_id: string | null;
  created_at: string;
}
export interface DraftRequestPage {
  approval_mode: ApprovalMode;
  items: DraftRequest[];
  total: number;
  page: number;
  page_size: number;
}
export interface ResultShare {
  share_id: string;
  result_id: string;
  recipient_id: string;
  created_at: string;
}
export interface PFMEARevisionDraft {
  draft_id: string;
  task_id: string;
  result_id: string;
  fmea_id: string;
  status: "pending" | "draft" | "cancelled";
  approval_mode: ApprovalMode;
  source_version: number;
  source_lock_version: number;
  source_digest: string;
  old_title: string;
  proposed_title: string;
  created_at: string;
}
export interface InstallationChoice {
  installation_id: string;
  plugin_key: string;
  plugin_version: string;
}
export interface TaskMessageCreate {
  content: string;
  idempotency_key: string;
}
export interface TaskMessageAccepted {
  message_id: string;
  sequence: number;
  state: "queued" | "claimed" | "accepted";
}
export interface TaskControl {
  action: TaskAction;
  run_id?: string | null;
  expected_epoch?: number | null;
  checkpoint_id?: string | null;
  idempotency_key: string;
}
export interface TaskControlOut {
  control_id: string;
  task_id: string;
  task_status: TaskStatus;
  run_id: string | null;
  run_status: RunStatus | null;
  lease_epoch: number | null;
}
interface RuntimeSourceFields {
  receipt_id: string;
  source_capa_id: string;
  projection_digest: string;
  data_class: "internal";
}
export type RuntimeSource = RuntimeSourceFields & (
  { projection_id: "capa.d4.summary.masked.v1" }
  | { projection_id: EvidenceCapability; source_object_id: string }
);
export interface EventPayload {
  stage: string | null;
  message: string | null;
  completed: number | null;
  total: number | null;
}
export interface ResultPayload {
  explanations: string[];
  support: string[];
  opposition: string[];
  missing_information: string[];
  conditional_recommendations: string[];
}
export interface RuntimeResult {
  result_id: string;
  task_id: string;
  run_id: string;
  data_class: "restricted";
  payload: ResultPayload;
  sources: RuntimeSource[];
}
export interface ReadonlyCheckpoint {
  checkpoint_id: string;
  task_id: string;
  run_id: string;
  lease_epoch: number;
  tenant_generation: number;
  accepted_message_seq: number;
  update_sequence: number;
  created_at: string;
  sources: RuntimeSource[];
  is_latest: boolean;
  prefix_eligible: boolean;
  business_compensation?: { request_id: string; verification_id: string; state: "employee_review" }[];
}
export interface RecoveryCheckpoint {
  checkpoint_type:"d4_recovery_v1";checkpoint_id:string;task_id:string;run_id:string;lease_epoch:number;tenant_generation:number;accepted_message_seq:number;update_sequence:number;protocol:"d4-recovery.v1";resume_position:"restart_from_start";created_at:string;
}
interface ItemBase {
  sequence: number;
  created_at: string;
}
export type ActivityItem = ItemBase & ({
  kind: "message";
  data: {
    message_id: string;
    sequence: number;
    author_id: string;
    content: string;
    data_class: "restricted";
    state: "queued" | "claimed" | "received";
  };
} | {
  kind: "ack";
  data: {
    batch_id: string;
    state: "received";
  };
} | {
  kind: "run_created" | "claim" | "finish";
  data: {
    run_id: string;
    installation_id: string;
    plugin_version: string;
    run_status: RunStatus;
    lease_epoch: number;
  };
} | {
  kind: "control";
  data: {
    control_id: string;
    action: TaskAction;
    run_id: string | null;
    resulting_run_id: string | null;
    checkpoint_id: string | null;
  };
} | {
  kind: "event";
  data: ({
    event_id: string;
    task_id: string;
    run_id: string;
    event_type: "progress" | "query_completed";
    data_class: "restricted";
    payload: EventPayload;
    sources: RuntimeSource[];
  } | {
    event_id: string;
    task_id: string;
    run_id: string;
    event_type: "progress";
    presentation_code: "plugin_running";
    created_at: string;
    sources: [
    ];
  });
} | {
  kind: "result";
  data: RuntimeResult;
} | {
  kind: "checkpoint";
  data: ReadonlyCheckpoint | RecoveryCheckpoint;
});
export interface ActivityPage {
  task_id: string;
  visibility?: "private" | "shared";
  task_status: TaskStatus;
  run_id: string | null;
  run_status: RunStatus | null;
  lease_epoch: number | null;
  window_end_sequence: number;
  next_before_sequence: number | null;
  items: ActivityItem[];
}
export interface ActivityQuery {
  page_size: number;
  before_sequence?: number;
  window_end_sequence?: number;
}

export interface SCARDraft {
  draft_id: string;
  task_id: string;
  result_id: string;
  supplier_id: string;
  inspection_id: string;
  scar_id: string | null;
  status: "pending" | "saved" | "cancelled";
  approval_mode: ApprovalMode;
  part_no: string;
  lot_no: string;
  source_digest: string;
  description: string;
  requested_action: string;
  created_at: string;
}


export interface PFMEAControlSource {
  result_id: string;
  fmea_id: string;
}

export interface PFMEAControl {
  step_id: string;
  step: string;
  mode: string;
  cause_id: string;
  cause: string;
  control_id: string;
  kind: "PreventionControl" | "DetectionControl";
  name: string;
  shared: boolean;
  detection_step_id: string | null;
  detection_step: string | null;
}

export interface PFMEAControlReceipt extends PFMEAControlSource {
  task_id: string;
  document_no: string;
  version_id: string;
  version: string;
}

export interface PFMEAControlChoices extends PFMEAControlReceipt {
  title: string;
  controls: PFMEAControl[];
  saved: PFMEAControlReceipt | null;
}

export interface PFMEAControlProposal extends PFMEAControlSource {
  version_id: string;
  step_id: string;
  cause_id: string;
  control_id: string;
  proposed: string;
  reason: string;
}

export interface PFMEAControlPreview extends PFMEAControlProposal, PFMEAControlReceipt {
  control: PFMEAControl;
  evidence: string[];
  impacts: {
    cp_id: string;
    document_no: string;
    version: number;
    item_id: string;
    step_id: string;
    step_no: string | null;
    characteristic_no: string | null;
    product_characteristic: string | null;
    process_characteristic: string | null;
    special_class: string | null;
    control_method: string | null;
    sample_frequency: string | null;
    reaction_plan: string | null;
  }[];
  preview_token: string;
  expires_at: number;
}
