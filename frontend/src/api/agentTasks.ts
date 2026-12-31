import client from "./client";
import { evidenceCapabilities } from "../types/agentTask";
import type {
  ActivityPage, ActivityQuery, AgentTask, ApprovalMode, DraftRequest, DraftRequestPage,
  InstallationChoice, ModelChoice, PFMEARevisionDraft, ReadonlyCheckpoint, ResultShare, RuntimeResult,
  SCARDraft, TaskCapability, TaskControl, TaskControlOut, TaskCreate, TaskMessageAccepted, TaskMessageCreate,
  TaskWorkflow, PFMEAControlSource, PFMEAControlProposal, PFMEAControlPreview, PFMEAControlChoices, PFMEAControlReceipt,
} from "../types/agentTask";
// Validate every user read before retaining restricted content. Unknown keys and
// union variants fail closed, including axios' raw invalid-JSON string fallback.
type Check = (v: unknown) => boolean;
const str = (max = 10000): Check => v => typeof v === "string" && v.length <= max;
const uuid: Check = v => typeof v === "string" && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(v);
const date: Check = v => typeof v === "string" && Number.isFinite(Date.parse(v));
const int = (min = 0, max = Number.MAX_SAFE_INTEGER): Check => v => typeof v === "number" && Number.isSafeInteger(v) && v >= min && v <= max;
const lit = (...values: unknown[]): Check => v => values.includes(v);
const nullable = (check: Check): Check => v => v === null || check(v);
const list = (check: Check, min = 0, max = 50): Check => v => Array.isArray(v) && v.length >= min && v.length <= max && v.every(check);
const object = (fields: Record<string, Check>): Check => v => typeof v === "object" && v !== null && !Array.isArray(v) && Object.keys(v).length === Object.keys(fields).length && Object.entries(fields).every(([key, check]) => Object.prototype.hasOwnProperty.call(v, key) && check((v as Record<string, unknown>)[key]));
const taskStatus = lit("blocked_capability", "ready", "paused", "completed", "failed", "cancelled");
const runStatus = lit("pending", "active", "paused", "stopped", "completed", "failed");
const action = lit("pause", "resume", "cancel", "restart");
const approvalMode = lit("auto", "manual", "full");
const sourceFields: Record<string, Check> = {
  receipt_id: uuid,
  source_capa_id: uuid,
  projection_digest: v => typeof v === "string" && /^[a-f0-9]{64}$/.test(v),
  data_class: lit("internal")
};
const capaSource = object({ ...sourceFields, projection_id: lit("capa.d4.summary.masked.v1") });
const secondarySource = object({ ...sourceFields, projection_id: lit(...Object.keys(evidenceCapabilities)), source_object_id: uuid });
const source: Check = value => capaSource(value) || secondarySource(value);
const sources = list(source, 1, 20);
const eventPayload = object({
  stage: nullable(str(100)),
  message: nullable(str(1000)),
  completed: nullable(int(0, 1000000)),
  total: nullable(int(0, 1000000))
});
const analysis = list(str(2000), 0, 20);
const result = object({
  result_id: uuid,
  task_id: uuid,
  run_id: uuid,
  data_class: lit("restricted"),
  payload: object({
    explanations: analysis,
    support: analysis,
    opposition: analysis,
    missing_information: analysis,
    conditional_recommendations: analysis
  }),
  sources
});
const checkpointFields = {
  checkpoint_id: uuid,
  task_id: uuid,
  run_id: uuid,
  lease_epoch: int(),
  tenant_generation: int(),
  accepted_message_seq: int(),
  update_sequence: int(1),
  created_at: date,
  sources,
  is_latest: lit(true, false),
  prefix_eligible: lit(true, false)
};
const oldCheckpoint = object(checkpointFields);
const currentCheckpoint = object({
  ...checkpointFields, business_compensation: list(object({
    request_id: uuid, verification_id: uuid, state: lit("employee_review"),
  })),
});
const recoveryCheckpoint = object({checkpoint_type:lit('d4_recovery_v1'),checkpoint_id:uuid,task_id:uuid,run_id:uuid,lease_epoch:int(),tenant_generation:int(),accepted_message_seq:int(),update_sequence:int(1),protocol:lit('d4-recovery.v1'),resume_position:lit('restart_from_start'),created_at:date});
const checkpoint: Check = value => oldCheckpoint(value) || currentCheckpoint(value);
const run = object({
  run_id: uuid,
  installation_id: uuid,
  plugin_version: str(),
  run_status: runStatus,
  lease_epoch: int()
});
const eventSourced = object({
  event_id: uuid,
  task_id: uuid,
  run_id: uuid,
  event_type: lit("progress", "query_completed"),
  data_class: lit("restricted"),
  payload: eventPayload,
  sources
});
const eventRunning = object({
  event_id: uuid,
  task_id: uuid,
  run_id: uuid,
  event_type: lit("progress"),
  presentation_code: lit("plugin_running"),
  created_at: date,
  sources: list(source, 0, 0)
});
const variants: Record<string, Check> = {
  message: object({
    message_id: uuid,
    sequence: int(1),
    author_id: uuid,
    content: str(),
    data_class: lit("restricted"),
    state: lit("queued", "claimed", "received")
  }),
  ack: object({ batch_id: uuid, state: lit("received") }),
  run_created: run,
  claim: run,
  finish: run,
  control: object({
    control_id: uuid,
    action,
    run_id: nullable(uuid),
    resulting_run_id: nullable(uuid),
    checkpoint_id: nullable(uuid)
  }),
  event: v => eventSourced(v) || eventRunning(v),
  result,
  checkpoint: value=>checkpoint(value) || recoveryCheckpoint(value),
};
const item: Check = v => {
  if (typeof v !== "object" || v === null || !("kind" in v) || typeof v.kind !== "string" || !Object.prototype.hasOwnProperty.call(variants, v.kind))
    return false;
  return object({
    sequence: int(1),
    created_at: date,
    kind: lit(v.kind),
    data: variants[v.kind]
  })(v);
};
const taskFields = {
  task_id: uuid,
  target_capa_id: uuid,
  factory_id: uuid,
  preferred_installation_id: uuid,
  status: taskStatus,
  approval_mode: approvalMode,
  created_at: date,
  updated_at: date
};
const modelProfile=lit('model_d4_candidate_v1','model_d5_proposal_v1','model_d5_proposal_r6_v1');
const modelDeployment = object({ deployment_id: uuid, name: str(), version: str(),profile:modelProfile });
const task: Check = value => object({ ...taskFields, model_deployment: nullable(modelDeployment) })(value) || object(taskFields)(value);
const controlOut = object({
  control_id: uuid,
  task_id: uuid,
  task_status: taskStatus,
  run_id: nullable(uuid),
  run_status: nullable(runStatus),
  lease_epoch: nullable(int())
});
function parse<T>(value: unknown, check: Check): T {
  if (!check(value))
    throw new Error("Invalid Agent response");
  return value as T;
}
export function parseActivityPage(value: unknown): ActivityPage {
  const fields = {
    task_id: uuid,
    task_status: taskStatus,
    run_id: nullable(uuid),
    run_status: nullable(runStatus),
    lease_epoch: nullable(int()),
    window_end_sequence: int(),
    next_before_sequence: nullable(int(1)),
    items: list(item)
  };
  const page = parse<ActivityPage>(value, candidate => object(fields)(candidate)
    || object({ ...fields, visibility: lit("private", "shared") })(candidate));
  if ((page.run_id === null) !== (page.run_status === null) || (page.run_id === null) !== (page.lease_epoch === null) || (page.next_before_sequence !== null && page.next_before_sequence > page.window_end_sequence + 1) || page.items.some((entry, i) => entry.sequence > page.window_end_sequence || (i > 0 && entry.sequence <= page.items[i - 1].sequence)))
    throw new Error("Invalid Agent page bounds");
  return page;
}
const base = "/agent/tasks";
export async function getTaskAvailability(signal?: AbortSignal): Promise<{
  enabled: true;
}> {
  return parse((await client.get(`${base}/availability`, { signal })).data, object({ enabled: lit(true) }));
}
export async function listTaskInstallations(reportId: string, signal?: AbortSignal): Promise<{
  items: InstallationChoice[];
}> {
  return parse((await client.get(`${base}/installations`, { params: { report_id: reportId }, signal })).data, object({ items: list(object({ installation_id: uuid, plugin_key: str(), plugin_version: str() }), 0, 1000) }));
}
export async function listTasks(query: {
  page: number;
  page_size: number;
} = { page: 1, page_size: 20 }, signal?: AbortSignal): Promise<{
  items: AgentTask[];
  total: number;
  page: number;
  page_size: number;
}> {
  return parse((await client.get(base, { params: query, signal })).data, object({
    items: list(task, 0, 100),
    total: int(),
    page: int(1),
    page_size: int(1, 100)
  }));
}
export async function getTask(taskId: string, signal?: AbortSignal): Promise<AgentTask> {
  return parse((await client.get(`${base}/${taskId}`, { signal })).data, task);
}

export async function getTaskCapabilities(taskId: string, reportId: string, signal?: AbortSignal): Promise<TaskCapability[]> {
  const fields = {
    kind: lit("context"), required_permission: lit("VIEW"), projection: lit("masked"), approval_floor: lit("DIRECT"),
    report_id: lit(reportId), factory_id: uuid, product_line_code: str(20),
  };
  const checks = [
    object({ ...fields, id: lit("capa.d4.summary.masked.v1"), module: lit("capa") }),
    ...Object.entries(evidenceCapabilities).map(([id, info]) =>
      object({ ...fields, id: lit(id), module: lit(info.module), source_object_ids: list(uuid, 1, 1000) })),
  ];
  const response = parse<{ items: TaskCapability[] }>((await client.get(`${base}/${taskId}/capabilities`, { signal })).data, object({
    items: list(value => checks.some(check => check(value)), 0, checks.length),
  }));
  return response.items;
}
export async function createTask(body: TaskCreate, signal?: AbortSignal): Promise<AgentTask> {
  return parse((await client.post(base, body, { signal })).data, task);
}
type IqcQuery = { report_id: string; installation_id: string; inspection_id?: string };
export type InspectionOption = {
  inspection_id: string;
  sources: { kind: "IQC" | "供应商" | "PFMEA" | "控制计划"; label: string; version: string }[];
};
export async function listIqcEvidence(body: IqcQuery, signal: AbortSignal): Promise<InspectionOption[]> {
  const source = object({ kind: lit("IQC", "供应商", "PFMEA", "控制计划"), label: str(512),
    version: v => typeof v === "string" && /^[0-9a-f]{64}$/.test(v) });
  const option = object({ inspection_id: body.inspection_id ? lit(body.inspection_id) : uuid, sources: list(source, 1, 1000) });
  const value = parse<{items: InspectionOption[]}>((await client.post(`${base}/iqc-evidence/options`, body, { signal })).data,
    object({ items: list(option, 0, 1000) }));
  if (value.items.some(item => item.sources[0].kind !== "IQC")) throw new Error("Invalid IQC evidence");
  return value.items;
}
export async function startIqcEvidence(body: Required<IqcQuery> & { request_key: string; reviewed: string[] },
  signal: AbortSignal): Promise<AgentTask> {
  const value = parse<AgentTask>((await client.post(`${base}/iqc-evidence`, body, { signal })).data, task);
  if (value.target_capa_id !== body.report_id || value.preferred_installation_id !== body.installation_id ||
      value.model_deployment) throw new Error("Invalid IQC task");
  return value;
}


export interface Investigation {
  draft_id: string;
  task_id: string;
  result_id: string;
  approval_mode: ApprovalMode;
  status: "reviewing" | "pending" | "saved" | "rejected" | "cancelled";
  review: "manual" | "direct" | "reviewing" | "clear" | "allow" | "deny" | "human" | "unavailable";
  created_at: string;
  document_no: string;
  source_digest: string;
  receipts: string[];
  references: string[];
  evidence: string[];
  opposition: string[];
  follow_up: string[];
}

const investigation = object({
  task_id: uuid, draft_id: uuid, result_id: uuid, approval_mode: approvalMode,
  status: lit("reviewing", "pending", "saved", "rejected", "cancelled"),
  review: lit("manual", "direct", "reviewing", "clear", "allow", "deny", "human", "unavailable"),
  created_at: date, document_no: str(100), receipts: list(uuid, 1, 20),
  source_digest: v => typeof v === "string" && /^[a-f0-9]{64}$/.test(v),
  references: list(str(2000), 1, 20), evidence: analysis, opposition: analysis, follow_up: analysis,
});
export async function listInvestigations(taskId: string, page: number, signal: AbortSignal) {
  const response = await client.get(`${base}/${taskId}/investigation-drafts`, { params: { page }, signal });
  const value = parse<{ items: Investigation[]; total: number; page: number; page_size: number }>(
    response.data, object({ items: list(investigation, 0, 5), total: int(), page: int(1), page_size: lit(5) }));
  if (value.page !== page || value.items.some(item => item.task_id !== taskId))
    throw new Error("Invalid investigation page");
  return value;
}

export async function prepareInvestigation(taskId: string, body: {
  result_id: string; idempotency_key: string; expected_mode: ApprovalMode;
}, signal: AbortSignal) {
  const response = await client.post(`${base}/${taskId}/investigation-drafts`, body, { signal, timeout: 30000 });
  const value = parse<Investigation>(response.data, investigation);
  if (value.task_id !== taskId || value.result_id !== body.result_id || value.approval_mode !== body.expected_mode)
    throw new Error("Invalid investigation receipt");
  return value;
}

export async function decideInvestigation(item: Investigation, decision: "save" | "reject" | "cancel", signal: AbortSignal) {
  const response = await client.post(`${base}/${item.task_id}/investigation-drafts/${item.draft_id}/decision`, { decision }, { signal });
  const value = parse<Investigation>(response.data, investigation);
  const expected = { save: "saved", reject: "rejected", cancel: "cancelled" }[decision];
  if (value.task_id !== item.task_id || value.draft_id !== item.draft_id || value.result_id !== item.result_id ||
      value.source_digest !== item.source_digest || value.approval_mode !== item.approval_mode || value.status !== expected)
    throw new Error("Invalid investigation decision");
  return value;
}

const draft = object({
  request_id: uuid, task_id: uuid, result_id: uuid, recommendation_index: int(0, 19),
  approval_mode: approvalMode, status: lit("pending", "saved", "cancelled"), proposed_text: str(2000),
  source_digest: v => typeof v === "string" && /^[a-f0-9]{64}$/.test(v),
  verification_id: nullable(uuid), created_at: date
});
export async function setDraftApprovalMode(taskId: string, approval_mode: ApprovalMode, signal: AbortSignal): Promise<AgentTask> {
  const value = parse<AgentTask>((await client.put(`${base}/${taskId}/approval-mode`, { approval_mode }, { signal })).data, task);
  if (value.task_id !== taskId) throw new Error("Invalid Agent task");
  return value;
}
export async function listTaskDraftRequests(taskId: string, page: number, signal: AbortSignal): Promise<DraftRequestPage> {
  const value = parse<DraftRequestPage>((await client.get(`${base}/${taskId}/draft-requests`, { params: { page }, signal })).data,
    object({ approval_mode: approvalMode, items: list(draft, 0, 10), total: int(), page: int(1), page_size: int(1, 10) }));
  if (value.page !== page || value.items.some(item => item.task_id !== taskId))
    throw new Error("Invalid Agent draft page");
  return value;
}
export async function requestTaskDraft(taskId: string, body: {
  result_id: string; recommendation_index: number; idempotency_key: string;
}, signal: AbortSignal): Promise<DraftRequest> {
  const value = parse<DraftRequest>((await client.post(`${base}/${taskId}/draft-requests`, body, { signal })).data, draft);
  if (value.task_id !== taskId || value.result_id !== body.result_id || value.recommendation_index !== body.recommendation_index)
    throw new Error("Invalid draft receipt");
  return value;
}
export async function decideTaskDraft(taskId: string, requestId: string, decision: "save" | "cancel", signal: AbortSignal): Promise<DraftRequest> {
  const value = parse<DraftRequest>((await client.post(`${base}/${taskId}/draft-requests/${requestId}/decision`, { decision }, { signal })).data, draft);
  if (value.task_id !== taskId || value.request_id !== requestId) throw new Error("Invalid draft decision receipt");
  return value;
}
export async function appendTaskMessage(taskId: string, body: TaskMessageCreate, signal?: AbortSignal): Promise<TaskMessageAccepted> {
  return parse((await client.post(`${base}/${taskId}/messages`, body, { signal })).data, object({ message_id: uuid, sequence: int(1), state: lit("queued", "claimed", "accepted") }));
}
export async function controlTask(taskId: string, body: TaskControl, signal?: AbortSignal): Promise<TaskControlOut> {
  return parse((await client.post(`${base}/${taskId}/control`, body, { signal })).data, controlOut);
}
export async function getTaskActivity(taskId: string, query: ActivityQuery, signal?: AbortSignal): Promise<ActivityPage> {
  const page = parseActivityPage((await client.get(`${base}/${taskId}/activity`, { params: query, signal })).data);
  if (page.task_id !== taskId || page.items.length > query.page_size)
    throw new Error("Invalid Agent task page");
  return page;
}
export async function getTaskResult(taskId: string, resultId: string, signal?: AbortSignal): Promise<RuntimeResult> {
  return parse((await client.get(`${base}/${taskId}/results/${resultId}`, { signal })).data, result);
}
const share = object({ share_id: uuid, result_id: uuid, recipient_id: uuid, created_at: date });
const sharePath = (taskId: string, resultId: string) => `${base}/${taskId}/results/${resultId}/shares`;
export async function listResultShares(taskId: string, resultId: string, signal: AbortSignal): Promise<ResultShare[]> {
  const data = parse<{ items: ResultShare[] }>((await client.get(sharePath(taskId, resultId), { signal })).data,
    object({ items: list(share) }));
  if (data.items.some(item => item.result_id !== resultId)) throw new Error("Invalid share");
  return data.items;
}
export async function createResultShare(taskId: string, resultId: string, recipient_username: string, signal: AbortSignal): Promise<ResultShare> {
  const data = parse<ResultShare>((await client.post(sharePath(taskId, resultId), { recipient_username }, { signal })).data, share);
  if (data.result_id !== resultId) throw new Error("Invalid share");
  return data;
}
export async function revokeResultShare(taskId: string, resultId: string, shareId: string, signal: AbortSignal): Promise<void> {
  await client.delete(`${sharePath(taskId, resultId)}/${shareId}`, { signal });
}
export async function getSharedResult(shareId: string, signal: AbortSignal): Promise<RuntimeResult> {
  return parse((await client.get(`${base}/shared-results/${shareId}`, { signal })).data, result);
}
const pfmeaDraft = object({
  draft_id: uuid, task_id: uuid, result_id: uuid, fmea_id: uuid, status: lit("pending", "draft", "cancelled"),
  approval_mode: approvalMode, source_version: int(), source_lock_version: int(),
  source_digest: sourceFields.projection_digest, old_title: str(200), proposed_title: str(200), created_at: date,
});
const pfmeaDraftPath = (taskId: string) => `${base}/${taskId}/pfmea-revision-drafts`;
export async function listPFMEARevisionDrafts(taskId: string, signal: AbortSignal): Promise<PFMEARevisionDraft[]> {
  const data = parse<{ items: PFMEARevisionDraft[] }>((await client.get(pfmeaDraftPath(taskId), { signal })).data,
    object({ items: list(pfmeaDraft) }));
  if (data.items.some(item => item.task_id !== taskId)) throw new Error("Invalid PFMEA draft");
  return data.items;
}
export async function requestPFMEARevisionDraft(taskId: string, body: {
  result_id: string; fmea_id: string; proposed_title: string; idempotency_key: string;
}, signal: AbortSignal): Promise<PFMEARevisionDraft> {
  const data = parse<PFMEARevisionDraft>((await client.post(pfmeaDraftPath(taskId), body, { signal })).data, pfmeaDraft);
  if (data.task_id !== taskId || data.result_id !== body.result_id || data.fmea_id !== body.fmea_id)
    throw new Error("Invalid PFMEA draft receipt");
  return data;
}
export async function decidePFMEARevisionDraft(taskId: string, draftId: string, decision: "save" | "cancel", signal: AbortSignal): Promise<PFMEARevisionDraft> {
  const data = parse<PFMEARevisionDraft>((await client.post(`${pfmeaDraftPath(taskId)}/${draftId}/decision`, { decision }, { signal })).data, pfmeaDraft);
  if (data.task_id !== taskId || data.draft_id !== draftId) throw new Error("Invalid PFMEA decision");
  return data;
}
export async function getTaskCheckpoint(taskId: string, checkpointId: string, signal?: AbortSignal): Promise<ReadonlyCheckpoint> {
  return parse((await client.get(`${base}/${taskId}/checkpoints/${checkpointId}`, { signal })).data, checkpoint);
}

export async function listModelDeployments(signal?: AbortSignal): Promise<{items: ModelChoice[]}> {
  const fields = { deployment_id: uuid, name: str(), version: str(), kind: lit('local', 'cloud'), profile: modelProfile };
  const choice: Check = value => object({ ...fields, installation_id: uuid })(value) || object(fields)(value);
  return parse((await client.get('/agent/models', { signal })).data, object({ items: list(choice, 0, 1000) }));
}
export async function launchTask(taskId: string, signal?: AbortSignal): Promise<{task_id:string;status:string}> {
  const value = parse<{task_id:string;status:string}>((await client.post(`${base}/${taskId}/launch`, {}, {signal,timeout:130000})).data, object({task_id:uuid,status:str(100)}));
  if (value.task_id !== taskId) throw new Error('Invalid task launch');
  return value;
}
export async function getTaskWorkflow(taskId:string, signal?:AbortSignal):Promise<TaskWorkflow> {
  const fields = { status: str(100), question: nullable(str(2000)), checkpoint_id: nullable(uuid) };
  const kind = lit('answer', 'proposal', 'needs_input', 'no_result', 'failed');
  const delivery = nullable(value => object({ kind })(value) || object({ kind, message: nullable(str(4000)) })(value));
  return parse((await client.get(`${base}/${taskId}/workflow`, { signal })).data,
    value => object({ ...fields, delivery })(value) || object(fields)(value));
}

export interface D5CheckpointReference {checkpoint_id:string;run_id:string;created_at:string;}
export async function listTaskD5Checkpoints(taskId:string,page=1,signal?:AbortSignal):Promise<{items:D5CheckpointReference[];total:number;page:number;page_size:number}>{
  return parse((await client.get(`${base}/${taskId}/d5-checkpoints`,{params:{page,page_size:20},signal})).data,object({items:list(object({checkpoint_id:uuid,run_id:uuid,created_at:date}),0,20),total:int(),page:lit(page),page_size:lit(20)}));
}

const scarDraft = object({
  draft_id: uuid, task_id: uuid, result_id: uuid, supplier_id: uuid, inspection_id: uuid,
  scar_id: nullable(uuid), status: lit("pending", "saved", "cancelled"), approval_mode: approvalMode,
  part_no: str(100), lot_no: str(200), source_digest: sourceFields.projection_digest,
  description: str(2000), requested_action: str(2000), created_at: date,
});
const scarDraftPath = (taskId: string) => `/agent/tasks/${taskId}/scar-drafts`;

export async function listSCARDrafts(taskId: string, signal: AbortSignal): Promise<SCARDraft[]> {
  const data = parse<{ items: SCARDraft[] }>(
    (await client.get(scarDraftPath(taskId), { signal })).data, object({ items: list(scarDraft) }),
  );
  if (data.items.some(item => item.task_id !== taskId)) throw new Error("Invalid SCAR draft task");
  return data.items;
}

type SCARSource = Pick<SCARDraft, "result_id" | "supplier_id" | "inspection_id">;
type SCARPreview = SCARSource & Pick<SCARDraft, "description" | "requested_action">;
export type SCARBatch = SCARSource & { supplier_no: string; inspection_no: string; lot_no: string };

export async function listSCARBatches(result: RuntimeResult, signal: AbortSignal) {
  const response = await client.get(`${scarDraftPath(result.task_id)}/batches`, {
    params: { result_id: result.result_id }, signal,
  });
  const bound = (kind: string): Check => value => result.sources.some(source =>
    source.projection_id === kind && "source_object_id" in source && source.source_object_id === value);
  return parse<SCARBatch[]>(response.data, list(object({
    result_id: lit(result.result_id), supplier_id: bound("supplier.read_quality"),
    inspection_id: bound("iqc.read_inspection"), supplier_no: str(50), inspection_no: str(50), lot_no: str(50),
  }), 0, 20));
}

export async function previewSCARDraft(taskId: string, body: SCARSource, signal: AbortSignal) {
  const response = await client.post(`${scarDraftPath(taskId)}/preview`, body, { signal });
  return parse<SCARPreview>(response.data, object({
    result_id: lit(body.result_id), supplier_id: lit(body.supplier_id), inspection_id: lit(body.inspection_id),
    description: str(2000), requested_action: str(2000),
  }));
}

export async function requestSCARDraft(taskId: string, body: SCARPreview & {
  idempotency_key: string;
}, signal: AbortSignal): Promise<SCARDraft> {
  const data = parse<SCARDraft>((await client.post(scarDraftPath(taskId), body, { signal })).data, scarDraft);
  if (data.task_id !== taskId || data.result_id !== body.result_id || data.supplier_id !== body.supplier_id
    || data.inspection_id !== body.inspection_id) throw new Error("Invalid SCAR draft source");
  return data;
}

export async function decideSCARDraft(taskId: string, draftId: string, decision: "save" | "cancel", signal: AbortSignal) {
  const data = parse<SCARDraft>((await client.post(`${scarDraftPath(taskId)}/${draftId}/decision`, { decision }, { signal })).data, scarDraft);
  if (data.task_id !== taskId || data.draft_id !== draftId) throw new Error("Invalid SCAR draft");
  return data;
}


const revisionFields = { task_id: uuid, result_id: uuid, fmea_id: uuid, document_no: str(50), version_id: uuid, version: str(32) };
const revisionReceipt = object(revisionFields);
const targetFields = { step_id: str(256), cause_id: str(256), control_id: str(256) };
const controlChoice = object({
  ...targetFields, step: str(), mode: str(), cause: str(), kind: lit("PreventionControl", "DetectionControl"),
  name: str(), shared: lit(true, false), detection_step_id: nullable(str(256)), detection_step: nullable(str()),
});
const controlChoices = object({
  ...revisionFields, title: str(200), controls: list(controlChoice, 0, 5000), saved: nullable(revisionReceipt),
});
const controlPreview = object({
  ...revisionFields, ...targetFields, proposed: str(500), reason: str(500), control: controlChoice,
  impacts: list(object({
    cp_id: uuid, document_no: str(50), version: int(), item_id: uuid, step_id: str(256), step_no: nullable(str(50)),
    characteristic_no: nullable(str(50)), product_characteristic: nullable(str(200)), process_characteristic: nullable(str(200)),
    special_class: nullable(str(20)), control_method: nullable(str(200)), sample_frequency: nullable(str(50)), reaction_plan: nullable(str(200)),
  }), 0, 500),
  evidence: list(str(), 1, 20), preview_token: sourceFields.projection_digest, expires_at: int(1),
});

function matchesRevision(data: PFMEAControlReceipt, taskId: string, source: PFMEAControlSource) {
  return data.task_id === taskId && data.result_id === source.result_id && data.fmea_id === source.fmea_id;
}

const controlPath = (taskId: string) => `${base}/${taskId}/pfmea-control-drafts`;

export async function getPFMEAControls(taskId: string, body: PFMEAControlSource, signal: AbortSignal) {
  const data = parse<PFMEAControlChoices>((await client.post(`${controlPath(taskId)}/choices`, body, { signal })).data, controlChoices);
  if (!matchesRevision(data, taskId, body) || (data.saved && !matchesRevision(data.saved, taskId, body)))
    throw new Error("Invalid revision");
  return data;
}

export async function previewPFMEAControl(taskId: string, body: PFMEAControlProposal, signal: AbortSignal) {
  const data = parse<PFMEAControlPreview>((await client.post(`${controlPath(taskId)}/preview`, body, { signal })).data, controlPreview);
  if (!matchesRevision(data, taskId, body) || (Object.keys(body) as (keyof PFMEAControlProposal)[]).some(key => data[key] !== body[key])
    || data.control.step_id !== body.step_id || data.control.cause_id !== body.cause_id || data.control.control_id !== body.control_id)
    throw new Error("Invalid revision preview");
  return data;
}

export async function savePFMEAControl(taskId: string, proposal: PFMEAControlProposal, preview: PFMEAControlPreview, signal: AbortSignal) {
  const body = { ...proposal, preview_token: preview.preview_token, expires_at: preview.expires_at, confirm: "save_revision" };
  const data = parse<PFMEAControlReceipt>((await client.post(`${controlPath(taskId)}/save`, body, { signal })).data, revisionReceipt);
  if (!matchesRevision(data, taskId, body) || data.version_id === proposal.version_id) throw new Error("Invalid revision receipt");
  return data;
}
