import type { CapaOutcomeReview } from "../types/capaOutcomeReview";
import client from "./client";
import { capaRequestOwner } from "./capaRequestOwnership";
import { message } from "antd";
import type {
  CAPAReport, CAPAListResponse, D7RecommendationResponse, D4RecommendationResponse,
  D5RecommendationResponse, AdoptRequest, AdoptResponse, Verification, VerificationCreate,
  VerificationUpdate, D7NodeAction, D7NodeActionCreate, D7AutoFillRequest, D7AutoFillResponse,
  StageRun, D3ImportRun, D3ContainmentSnapshot, D3ImpactReport, D3AiAdvice, D3AdviceAdoption,
  D3Execution, D3ImportRequest, D3GenerateReportRequest, D3GenerateAdviceRequest,
  D3DecideAdviceRequest, D3ExecutionCreate, D3ExecutionUpdate, D3AdviceResponse, SupplierSCAR,
  SinkKnowledgeResponse, KnowledgeSinkOutcomeDetail,
} from "../types";

const signalOptions = (signal?: AbortSignal) => signal ? [{ signal }] as const : [] as const;

export class RecommendationBlockedError extends Error {
  detail: { blocked: true; reason: string; stages: StageRun[] };
  constructor(detail: { blocked: true; reason: string; stages: StageRun[] }) {
    super(detail.reason);
    this.detail = detail;
  }
}

export async function listCAPAs(params: {
  page?: number;
  page_size?: number;
  status?: string;
  product_line?: string;
  overdue?: boolean;
  pending_action?: boolean;
}): Promise<CAPAListResponse> {
  const resp = await client.get("/capa", { params });
  return resp.data;
}

export async function getCAPA(id: string, signal?: AbortSignal): Promise<CAPAReport> {
  const resp = await client.get(`/capa/${id}`, { signal });
  return resp.data;
}

export type CapaParticipant = { user_id: string; display_name: string | null; username: string };

export async function listCapaParticipants(id: string): Promise<CapaParticipant[]> {
  const response = await client.get<{ items: CapaParticipant[] }>(`/capa/${id}/participants`);
  return response.data.items;
}

export async function downloadCapaEvidence(id: string, documentNo: string, signal?: AbortSignal): Promise<void> {
  const response = await client.get<Blob>(`/capa/${id}/evidence-export`, { responseType: "blob", signal });
  if (signal?.aborted || capaRequestOwner(signal)?.() === false) return;
  const url = URL.createObjectURL(response.data);
  const link = document.createElement("a");
  link.href = url;
  link.download = `${documentNo}-证据包.xlsx`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export type LateralAssessmentCandidate = {
  product_type_code: string;
  product_line_code: string;
  hit_criteria: string[];
};

export async function listManualLateralCandidates(id: string): Promise<LateralAssessmentCandidate[]> {
  const response = await client.get<{ items: LateralAssessmentCandidate[] }>(`/capa/${id}/lateral-diffusion/manual-assessment`);
  return response.data.items;
}

export async function saveManualLateralAssessment(id: string, assessments: Array<LateralAssessmentCandidate & {
  status: "evaluated";
  decision: "notify" | "skip";
  reason: string;
  responsible_user_id: string;
  follow_up_action: string;
  evidence_refs: string[];
}>): Promise<void> {
  await client.post(`/capa/${id}/lateral-diffusion/manual-assessment`, { assessments });
}

export async function triggerScar(
  id: string,
  body: {
    supplier_id: string;
    description?: string;
    requested_action?: string;
    due_date?: string | null;
    affected_batches?: string[];
  },
  signal?: AbortSignal,
): Promise<SupplierSCAR> {
  const resp = await client.post(`/capa/${id}/trigger-scar`, body, { signal });
  return resp.data;
}

export async function confirmRepeat(
  reportId: string,
  repeatConfirmed: boolean,
  signal?: AbortSignal,
): Promise<CAPAReport> {
  const resp = await client.post(`/capa/${reportId}/confirm-repeat`, {
    repeat_confirmed: repeatConfirmed,
  }, { signal });
  return resp.data;
}

export async function listCapaSupplierOptions(params?: {
  page?: number;
  page_size?: number;
  search?: string;
}, signal?: AbortSignal): Promise<{
  items: Array<{ supplier_id: string; supplier_no: string; name: string; status: string }>;
  total: number;
  page: number;
  page_size: number;
}> {
  const resp = await client.get("/capa/supplier-options", { params, signal });
  return resp.data;
}

export async function createCAPA(data: {
  title: string;
  document_no: string;
  severity: string;
  due_date?: string;
  product_line_code?: string;
  supplier_id?: string | null;
  origin?: { kind: "internal_incident"; document_no: string; evidence_ref: string };
  part_no?: string;
  part_revision?: string;
  lot_no?: string;
}): Promise<CAPAReport> {
  const resp = await client.post("/capa", data);
  return resp.data;
}

export async function updateCAPA(
  id: string,
  data: Record<string, unknown>,
  signal?: AbortSignal,
): Promise<CAPAReport> {
  const resp = await client.put(`/capa/${id}`, data, { signal });
  return resp.data;
}

export interface AdvanceRequest {
  target_state?: string;
  reject_reason?: string;
  closure_conclusion?: string;
  expected_outcome_revision?: string;
  expected_review_round_id?: string;
  d7_skip_reasons?: Array<{ fmea_id: string | null; node_id: string; reason: string }>;
}

export interface CAPAAdvanceResponse { capa: CAPAReport; warning: string | null }

export async function advanceCAPA(id: string, req: AdvanceRequest = {}, signal?: AbortSignal): Promise<CAPAReport> {
  const r = (await client.post(`/capa/${id}/advance`, req, { signal })).data as CAPAAdvanceResponse;
  if (r.warning && !signal?.aborted) message.warning(r.warning);
  return r.capa;
}

/** Manual knowledge resink for D8_CLOSURE / ARCHIVED CAPA (US-E2E-01.8). */
export async function sinkKnowledge(capaId: string, signal?: AbortSignal): Promise<SinkKnowledgeResponse> {
  const resp = await client.post(`/capa/${capaId}/sink-knowledge`, undefined, { signal });
  return resp.data;
}

/** Parse 422 knowledge-sink contract: detail.outcome blocked|failed. */
export function parseKnowledgeSinkError(err: unknown): KnowledgeSinkOutcomeDetail | null {
  const detail = (err as { response?: { status?: number; data?: { detail?: unknown } } })
    ?.response?.data?.detail;
  if (
    detail &&
    typeof detail === "object" &&
    detail !== null &&
    "outcome" in detail &&
    ((detail as KnowledgeSinkOutcomeDetail).outcome === "blocked" ||
      (detail as KnowledgeSinkOutcomeDetail).outcome === "failed")
  ) {
    return detail as KnowledgeSinkOutcomeDetail;
  }
  return null;
}

/** Human-readable advance/resink error; prefers knowledge-sink / lateral outcome messaging. */
export function formatCapaAdvanceError(
  err: unknown,
  fallback: string,
  labels?: { blocked?: string; failed?: string },
): string {
  const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (detail && typeof detail === "object" && detail !== null && "outcome" in detail) {
    const o = detail as { outcome?: string; stage?: string; message?: string; reason?: string };
    if (o.outcome === "blocked" || o.outcome === "failed") {
      const isLateral = o.stage === "lateral_diffusion";
      const base =
        o.outcome === "blocked"
          ? labels?.blocked ||
            (isLateral
              ? "横向扩散被阻断：LLM 未配置"
              : "知识库沉淀被阻断：LLM 未配置")
          : labels?.failed ||
            (isLateral ? "横向扩散失败，可重试" : "知识库沉淀失败，可重试");
      return o.message ? `${base}：${o.message}` : base;
    }
  }
  const sink = parseKnowledgeSinkError(err);
  if (sink) {
    const base =
      sink.outcome === "blocked"
        ? labels?.blocked || "知识库沉淀被阻断：LLM 未配置"
        : labels?.failed || "知识库沉淀失败，可重试";
    return sink.message ? `${base}：${sink.message}` : base;
  }
  if (typeof detail === "string" && detail) return detail;
  return fallback;
}

export async function decideLateralDiffusion(
  id: string,
  body: { decision: "notify" | "skip"; skip_reason?: string },
  signal?: AbortSignal,
): Promise<import("../types").LateralDiffusionProjection> {
  const resp = await client.post(`/capa/${id}/lateral-diffusion/decide`, body, { signal });
  return resp.data;
}

export async function rerunLateralDiffusion(
  id: string,
  signal?: AbortSignal,
): Promise<import("../types").LateralDiffusionProjection> {
  const resp = await client.post(`/capa/${id}/lateral-diffusion/rerun`, undefined, { signal });
  return resp.data;
}

export async function getD7Recommendations(id: string, signal?: AbortSignal): Promise<D7RecommendationResponse> {
  const resp = await client.get(`/capa/${id}/d7-fmea-recommendations`, ...signalOptions(signal));
  return resp.data;
}

export async function getD4Recommendations(id: string, signal?: AbortSignal): Promise<D4RecommendationResponse> {
  try {
    const resp = await client.get(`/capa/${id}/d4-fmea-recommendations`, ...signalOptions(signal));
    return resp.data;
  } catch (e: any) {
    if (e.response?.status === 422 && e.response?.data?.detail?.blocked === true) {
      throw new RecommendationBlockedError(e.response.data.detail);
    }
    throw e;
  }
}

export async function getD5Recommendations(id: string, signal?: AbortSignal): Promise<D5RecommendationResponse> {
  try {
    const resp = await client.get(`/capa/${id}/d5-fmea-recommendations`, ...signalOptions(signal));
    return resp.data;
  } catch (e: any) {
    if (e.response?.status === 422 && e.response?.data?.detail?.blocked === true) {
      throw new RecommendationBlockedError(e.response.data.detail);
    }
    throw e;
  }
}

export async function linkFMEA(id: string, fmea_id: string, signal?: AbortSignal): Promise<CAPAReport> {
  const resp = await client.post(`/capa/${id}/link-fmea`, null, {
    params: { fmea_id }, signal,
  });
  return resp.data;
}

export async function adoptRecommendation(capaId: string, req: AdoptRequest, signal?: AbortSignal): Promise<AdoptResponse> {
  const resp = await client.post(`/capa/${capaId}/adopt-recommendation`, req, ...signalOptions(signal));
  return resp.data;
}
export async function listVerifications(capaId: string, signal?: AbortSignal): Promise<Verification[]> {
  const resp = await client.get(`/capa/${capaId}/root-cause-verifications`, ...signalOptions(signal));
  return resp.data;
}
export async function createVerification(capaId: string, req: VerificationCreate, signal?: AbortSignal): Promise<Verification> {
  const resp = await client.post(`/capa/${capaId}/root-cause-verifications`, req, ...signalOptions(signal));
  return resp.data;
}
export async function updateVerification(capaId: string, vid: string, req: VerificationUpdate, signal?: AbortSignal): Promise<Verification> {
  const resp = await client.patch(`/capa/${capaId}/root-cause-verifications/${vid}`, req, ...signalOptions(signal));
  return resp.data;
}
export async function recordD7Action(capaId: string, req: D7NodeActionCreate, signal?: AbortSignal): Promise<D7NodeAction> {
  const resp = await client.post(`/capa/${capaId}/d7-node-actions`, req, ...signalOptions(signal));
  return resp.data;
}
export async function listD7Actions(capaId: string, signal?: AbortSignal): Promise<D7NodeAction[]> {
  const resp = await client.get(`/capa/${capaId}/d7-node-actions`, ...signalOptions(signal));
  return resp.data;
}
export async function autoFillD7(capaId: string, req: D7AutoFillRequest, signal?: AbortSignal): Promise<D7AutoFillResponse> {
  const resp = await client.post(`/capa/${capaId}/d7-auto-fill`, req, ...signalOptions(signal));
  return resp.data;
}

export async function generatePpt(
  reportId: string,
  signal?: AbortSignal,
  reviewMode: 'model'|'local' = 'model',
): Promise<{ reviewStatus: string; reviewRounds: number; exportId: string | null }> {
  const resp = await client.post(`/capa/${reportId}/ppt-export`, reviewMode==='local'?{review_mode:'local'}:{}, {
    responseType: "blob",
    signal,
    timeout: 120000,
  });
  if (signal?.aborted) throw new Error("export view invalidated");
  const reviewStatus = resp.headers["x-ppt-review-status"] || "skipped";
  const reviewRounds = parseInt(resp.headers["x-ppt-review-rounds"] || "0", 10);
  const exportId = resp.headers["x-ppt-export-id"] || null;
  const blob = new Blob([resp.data]);
  const url = window.URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  const cd = resp.headers["content-disposition"] || "";
  const m = cd.match(/filename\*=UTF-8''(.+)/);
  link.setAttribute("download", m ? decodeURIComponent(m[1]) : `8D_report_${reportId}.pptx`);
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.URL.revokeObjectURL(url);
  return { reviewStatus, reviewRounds, exportId };
}

export async function getPptExportReviewReport(
  reportId: string,
  exportId: string,
  signal?: AbortSignal,
): Promise<{ reviewReport: any }> {
  const resp = await client.get(`/capa/${reportId}/ppt-exports/${exportId}`, { signal });
  return { reviewReport: resp.data.review_report };
}

// ─── D3 Containment APIs ──────────────────────────────────────────────────────

export async function importD3Containment(
  capaId: string,
  req?: D3ImportRequest,
  signal?: AbortSignal,
): Promise<D3ImportRun> {
  const resp = await client.post(`/capa/${capaId}/d3/import`, req || {}, ...signalOptions(signal));
  return resp.data;
}

export async function getD3Runs(capaId: string, signal?: AbortSignal): Promise<D3ImportRun[]> {
  const resp = await client.get(`/capa/${capaId}/d3/runs`, ...signalOptions(signal));
  return resp.data;
}

export async function getD3Snapshots(capaId: string, runId?: string, signal?: AbortSignal): Promise<D3ContainmentSnapshot[]> {
  const params = runId ? { run_id: runId } : {};
  const resp = await client.get(`/capa/${capaId}/d3/snapshots`, { params, ...signalOptions(signal)[0] });
  return resp.data;
}

export async function generateD3Report(
  capaId: string,
  req: D3GenerateReportRequest,
  signal?: AbortSignal,
): Promise<D3ImpactReport> {
  const resp = await client.post(`/capa/${capaId}/d3/report`, req, ...signalOptions(signal));
  return resp.data;
}

export async function getD3Report(capaId: string, runId?: string, signal?: AbortSignal): Promise<D3ImpactReport | null> {
  const params = runId ? { run_id: runId } : {};
  const resp = await client.get(`/capa/${capaId}/d3/report`, { params, ...signalOptions(signal)[0] });
  return resp.data;
}

export async function generateD3Advice(
  capaId: string,
  req: D3GenerateAdviceRequest,
  signal?: AbortSignal,
): Promise<{ report_id: string; status: string }> {
  const resp = await client.post(`/capa/${capaId}/d3/advice`, req, ...signalOptions(signal));
  return resp.data;
}

export async function getD3Advice(capaId: string, runId?: string, signal?: AbortSignal): Promise<D3AdviceResponse> {
  const params = runId ? { run_id: runId } : {};
  const resp = await client.get(`/capa/${capaId}/d3/advice`, { params, ...signalOptions(signal)[0] });
  return resp.data;
}

export async function decideD3Advice(
  capaId: string,
  adviceId: string,
  req: D3DecideAdviceRequest,
  signal?: AbortSignal,
): Promise<D3AdviceAdoption> {
  const resp = await client.post(`/capa/${capaId}/d3/advice/${adviceId}/decision`, req, ...signalOptions(signal));
  return resp.data;
}

export async function getD3Adoptions(capaId: string, runId?: string, signal?: AbortSignal): Promise<D3AdviceAdoption[]> {
  const params = runId ? { run_id: runId } : {};
  const resp = await client.get(`/capa/${capaId}/d3/adoptions`, { params, ...signalOptions(signal)[0] });
  return resp.data;
}

export async function recordD3Execution(
  capaId: string,
  req: D3ExecutionCreate,
  signal?: AbortSignal,
): Promise<D3Execution> {
  const resp = await client.post(`/capa/${capaId}/d3/execution`, req, ...signalOptions(signal));
  return resp.data;
}

export async function updateD3Execution(
  capaId: string,
  executionId: string,
  req: D3ExecutionUpdate,
  signal?: AbortSignal,
): Promise<D3Execution> {
  const resp = await client.patch(`/capa/${capaId}/d3/execution/${executionId}`, req, ...signalOptions(signal));
  return resp.data;
}

export async function getD3Executions(capaId: string, runId?: string, signal?: AbortSignal): Promise<D3Execution[]> {
  const params = runId ? { run_id: runId } : {};
  const resp = await client.get(`/capa/${capaId}/d3/executions`, { params, ...signalOptions(signal)[0] });
  return resp.data;
}

// ─── D8 Doc Update Gate APIs (US-E2E-01.7) ────────────────────────────────────

export interface DocGateAnalysis {
  analysis_id?: string;
  status: "running" | "done" | "failed" | string;
  affected_docs?: DocGateAffectedDoc[] | null;
  error?: string | null;
  is_current?: boolean;
}

export interface DocGateAffectedDoc {
  doc_type: string;
  doc_id: string;
  doc_name: string;
  baseline_version_id?: string | null;
  baseline_version?: { major?: number; minor?: number; sha256?: string } | null;
  key_points: Array<Record<string, unknown>>;
  update_suggestion: string;
}

export interface DocGateAuditRow {
  doc_type: string;
  doc_id: string;
  doc_name: string;
  status: "passed" | "pending_update" | "incomplete" | string;
  version_bump: boolean;
  covered_count: number;
  total_count: number;
  coverage?: Array<Record<string, unknown>>;
  version_before?: Record<string, unknown> | null;
  version_after?: Record<string, unknown> | null;
}

export interface DocGateDecision {
  decision: "passed" | "blocked" | "deferred" | null;
  no_affected_confirmed?: boolean;
  version_snapshot?: Array<Record<string, unknown>>;
  revision?: number | null;
  defer_reason?: string | null;
  defer_owner?: string | null;
  defer_deadline?: string | null;
  decided_at?: string | null;
}

export async function docGateImpact(capaId: string, signal?: AbortSignal): Promise<DocGateAnalysis> {
  const resp = await (signal ? client.post(`/capa/${capaId}/doc-gate/impact`, undefined, { signal }) : client.post(`/capa/${capaId}/doc-gate/impact`));
  return resp.data;
}

export async function getDocGateImpact(capaId: string, signal?: AbortSignal): Promise<DocGateAnalysis> {
  const resp = await client.get(`/capa/${capaId}/doc-gate/impact`, ...signalOptions(signal));
  return resp.data;
}

export async function runDocGateAudit(capaId: string, signal?: AbortSignal): Promise<{
  decision: string;
  audits: DocGateAuditRow[];
  audit_run_id: string;
}> {
  const resp = await (signal ? client.post(`/capa/${capaId}/doc-gate/audit`, undefined, { signal }) : client.post(`/capa/${capaId}/doc-gate/audit`));
  return resp.data;
}

export async function getDocGateAudit(capaId: string, signal?: AbortSignal): Promise<{
  audit_run_id: string | null;
  audits: DocGateAuditRow[];
}> {
  const resp = await client.get(`/capa/${capaId}/doc-gate/audit`, ...signalOptions(signal));
  return resp.data;
}

export async function recordDocGateDefer(
  capaId: string,
  payload: { reason: string; owner_id: string; deadline: string },
  signal?: AbortSignal,
): Promise<{ decision: string }> {
  const resp = await client.post(`/capa/${capaId}/doc-gate/defer`, payload, ...signalOptions(signal));
  return resp.data;
}

export async function confirmNoAffected(capaId: string, reason: string, signal?: AbortSignal): Promise<{
  decision: string;
  no_affected_confirmed: boolean;
}> {
  const resp = await client.post(`/capa/${capaId}/doc-gate/confirm-no-affected`, { reason }, ...signalOptions(signal));
  return resp.data;
}

export async function getDocGateDecision(capaId: string, signal?: AbortSignal): Promise<DocGateDecision> {
  const resp = await client.get(`/capa/${capaId}/doc-gate/decision`, ...signalOptions(signal));
  return resp.data;
}

export async function getCapaOutcomeReview(id: string, signal?: AbortSignal): Promise<CapaOutcomeReview> {
  return (await client.get<CapaOutcomeReview>(`/capa/${id}/outcome-review`, { signal })).data;
}
