import client from "./client";
import { downloadExcel } from "../utils/excel";
import type { AuditProgram, AuditPlan, AuditFinding, AuditProgramListResponse, AuditPlanListResponse, AuditFindingListResponse, AuditStats, AuditChecklistItem, User, CustomerAuditStats, CustomerConfirmationRequest, FindingTransitionRequest } from "../types";
import type { InternalAuditReport, InternalAuditReportInput } from "../types";

export async function listAuditPrograms(params?: Record<string, unknown>): Promise<AuditProgramListResponse> {
  const resp = await client.get("/audit-programs/list", { params });
  return resp.data;
}

export async function createAuditProgram(data: Omit<AuditProgram, "program_id" | "program_no" | "created_at" | "status" | "created_by">): Promise<AuditProgram> {
  const resp = await client.post("/audit-programs", data);
  return resp.data;
}

export async function getAuditProgram(id: string): Promise<AuditProgram> {
  const resp = await client.get(`/audit-programs/${id}`);
  return resp.data;
}

export async function updateAuditProgram(id: string, data: Partial<Pick<AuditProgram, "program_year" | "audit_type" | "scope" | "criteria">>): Promise<AuditProgram> {
  const resp = await client.put(`/audit-programs/${id}`, data);
  return resp.data;
}

export async function deleteAuditProgram(id: string): Promise<void> {
  await client.delete(`/audit-programs/${id}`);
}

export async function listAuditPlans(params?: Record<string, unknown>): Promise<AuditPlanListResponse> {
  const resp = await client.get("/audit-plans", { params });
  return resp.data;
}

export async function createAuditPlan(data: Omit<AuditPlan, "audit_id" | "plan_no" | "created_at" | "status" | "created_by">): Promise<AuditPlan> {
  const resp = await client.post("/audit-plans", data);
  return resp.data;
}

export async function getAuditPlan(id: string): Promise<AuditPlan> {
  const resp = await client.get(`/audit-plans/${id}`);
  return resp.data;
}

export async function updateAuditPlan(id: string, data: Partial<AuditPlan>): Promise<AuditPlan> {
  const resp = await client.put(`/audit-plans/${id}`, data);
  return resp.data;
}

export async function deleteAuditPlan(id: string): Promise<void> {
  await client.delete(`/audit-plans/${id}`);
}

export async function startAuditPlan(id: string): Promise<AuditPlan> {
  const resp = await client.post(`/audit-plans/${id}/start`);
  return resp.data;
}

export async function completeAuditPlan(id: string, reportVersion?: number): Promise<AuditPlan> {
  const resp = await client.post(`/audit-plans/${id}/complete`, { report_version: reportVersion });
  return resp.data;
}

export async function cancelAuditPlan(id: string, reason?: string): Promise<AuditPlan> {
  const resp = await client.post(`/audit-plans/${id}/cancel`, reason ? { reason } : undefined);
  return resp.data;
}

export async function suspendInternalAuditPlan(id: string, reason: string, followUpDate: string): Promise<void> {
  await client.post(`/audit-plans/${id}/suspend`, { reason, follow_up_date: followUpDate });
}

export async function listInternalAuditParticipants(id: string): Promise<Pick<User, "user_id" | "username" | "display_name">[]> {
  const resp = await client.get(`/audit-plans/${id}/participants`);
  return resp.data;
}

export async function listInternalAuditReports(id: string): Promise<InternalAuditReport[]> {
  const resp = await client.get(`/audit-plans/${id}/reports`);
  return resp.data.items;
}

export async function saveInternalAuditReport(id: string, data: InternalAuditReportInput): Promise<InternalAuditReport> {
  const resp = await client.post(`/audit-plans/${id}/reports`, data);
  return resp.data;
}

export async function publishInternalAuditReport(id: string, version: number, recipient_ids: string[]): Promise<InternalAuditReport> {
  const resp = await client.post(`/audit-plans/${id}/reports/${version}/publish`, { recipient_ids });
  return resp.data;
}

export function downloadInternalAuditReport(id: string, number: string): Promise<void> {
  return downloadExcel(`/audit-plans/${id}/export`, {}, `${number}.xlsx`);
}

export async function listAuditFindings(params?: Record<string, unknown>): Promise<AuditFindingListResponse> {
  const resp = await client.get("/audit-findings", { params });
  return resp.data;
}

export async function createAuditFinding(data: Omit<AuditFinding, "finding_id" | "created_at" | "status" | "closed_at" | "created_by" | "capa_ref_id">): Promise<AuditFinding> {
  const resp = await client.post("/audit-findings", data);
  return resp.data;
}

export async function updateAuditFinding(id: string, data: Partial<AuditFinding>): Promise<AuditFinding> {
  const resp = await client.put(`/audit-findings/${id}`, data);
  return resp.data;
}

export async function closeAuditFinding(
  id: string,
  data?: { effectiveness_evidence: string },
): Promise<AuditFinding> {
  const resp = await client.post(`/audit-findings/${id}/close`, data);
  return resp.data;
}

export async function saveInternalAuditFollowUp(
  id: string, data: NonNullable<AuditFinding["follow_up"]> & { reason?: string },
): Promise<void> {
  await client.put(`/audit-findings/${id}/follow-up`, data);
}

export interface InternalAuditVerificationInput {
  implementation: { document_no: string; version: string; effective_date: string; reference: string };
  criteria: {
    minimum_changeovers: number; process_code: string; shift: string; spec_revision: string;
    lower_limit_mm: number; upper_limit_mm: number;
  };
  records: {
    changeover_id: string; process_code: string; shift: string; spec_revision: string;
    measured_at: string; outer_diameter_mm: number; reference: string;
  }[];
  release_block_check: { blocked_before_inspection: boolean; reference: string };
}

export interface InternalAuditVerification extends InternalAuditVerificationInput {
  verification_id: string;
  verified_by: string;
  verified_at: string;
  result: "passed" | "failed";
}

export async function listInternalAuditVerifications(id: string): Promise<InternalAuditVerification[]> {
  const response = await client.get(`/audit-findings/${id}/effectiveness-verifications`);
  return response.data.items;
}

export async function recordInternalAuditVerification(
  id: string, evidence: InternalAuditVerificationInput,
): Promise<InternalAuditVerification> {
  const response = await client.post(`/audit-findings/${id}/effectiveness-verifications`, evidence);
  return response.data;
}

export async function createCAPAFromFinding(id: string): Promise<{ capa_id: string; document_no: string }> {
  const resp = await client.post(`/audit-findings/${id}/create-capa`);
  return resp.data;
}

export async function getAuditStats(productLineCode?: string): Promise<AuditStats> {
  const resp = await client.get("/audit-programs", { params: { product_line_code: productLineCode } });
  return resp.data;
}

export async function getChecklistTemplates(): Promise<{ audit_type: string; name: string; items: AuditChecklistItem[] }[]> {
  const resp = await client.get("/audit-plans/checklist-templates");
  return resp.data;
}

export async function listAuditors(): Promise<User[]> {
  const resp = await client.get("/auditors");
  return resp.data;
}

export async function updateAuditorInfo(userId: string, data: {
  is_auditor: boolean; qualifications: string[]; last_qualification_date?: string;
  qualification_basis?: string; minimum_annual_audits?: number;
}): Promise<User> {
  const resp = await client.put(`/auditors/${userId}/auditor-info`, data);
  return resp.data;
}

// -- Customer Audit API --

export async function getCustomerAuditStats(params?: { product_line_code?: string }): Promise<CustomerAuditStats> {
  const resp = await client.get("/audit-plans/customer-stats", { params });
  return resp.data;
}

export async function listCustomerAudits(params?: Record<string, unknown>): Promise<AuditPlanListResponse> {
  const resp = await client.get("/audit-plans", { params: { audit_category: "customer", ...params } });
  return resp.data;
}

export async function createCustomerAudit(data: {
  audit_scope: string;
  audit_criteria: string;
  planned_date: string;
  customer_name?: string;
  customer_id?: string;
  customer_site?: string;
  product_id?: string;
  product_revision?: string;
  process_code?: string;
  external_report_no?: string;
  customer_auditors?: { name: string }[];
  source?: { kind: string; reference: string };
  customer_type: string;
  audit_mode?: string;
  lead_auditor?: string;
  team_members?: { user_id: string; username: string }[];
  checklist?: AuditChecklistItem[];
  product_line_code?: string;
}): Promise<AuditPlan> {
  const resp = await client.post("/audit-plans", { audit_category: "customer", ...data });
  return resp.data;
}

export async function updateCustomerAudit(id: string, data: Partial<AuditPlan>): Promise<AuditPlan> {
  const resp = await client.put(`/audit-plans/${id}`, data);
  return resp.data;
}

export async function confirmCustomerAudit(
  id: string,
  data: CustomerConfirmationRequest
): Promise<AuditPlan> {
  const resp = await client.put(`/audit-plans/${id}/customer-confirm`, data);
  return resp.data;
}

export async function transitionFinding(
  id: string,
  data: FindingTransitionRequest
): Promise<AuditFinding> {
  const resp = await client.post(`/audit-findings/${id}/transition`, data);
  return resp.data;
}

export async function confirmCustomerFinding(
  id: string,
  data: CustomerConfirmationRequest
): Promise<AuditFinding> {
  const resp = await client.post(`/audit-findings/${id}/customer-confirm`, data);
  return resp.data;
}

export function downloadCustomerAuditReport(id: string, number: string): Promise<void> {
  return downloadExcel(`/audit-plans/${id}/export`, {}, `${number}.xlsx`);
}
