import client from "./client";
import { downloadExcel } from "../utils/excel";
import type { ManagementReview, ManagementReviewListResponse, ReviewOutput, ManagementReviewReport, ReviewReportVersion } from "../types";

export async function listManagementReviews(params: {
  page?: number;
  page_size?: number;
  status?: string;
  product_line_code?: string;
}): Promise<ManagementReviewListResponse> {
  const resp = await client.get("/management-reviews", { params });
  return resp.data;
}

export async function getManagementReview(id: string): Promise<ManagementReview> {
  const resp = await client.get(`/management-reviews/${id}`);
  return resp.data;
}

export async function listReviewParticipants(id: string): Promise<{ user_id: string; username: string; display_name: string | null }[]> {
  const response = await client.get(`/management-reviews/${id}/participants`);
  return response.data;
}

export async function listEligibleReviewPeople(line?: string): Promise<{ user_id: string; username: string; display_name: string | null }[]> {
  const response = await client.get("/management-reviews/people", { params: { product_line_code: line } });
  return response.data;
}

export async function createManagementReview(data: {
  title: string;
  review_date: string;
  product_line_code?: string | null;
  location?: string | null;
  chair_person_id: string;
  participants?: { user_id: string; name: string; role: string; department: string }[] | null;
  period_start?: string;
  period_end?: string;
  as_of?: string;
}): Promise<ManagementReview> {
  const resp = await client.post("/management-reviews", data);
  return resp.data;
}

export async function updateManagementReview(
  id: string,
  data: Record<string, unknown>,
): Promise<ManagementReview> {
  const resp = await client.put(`/management-reviews/${id}`, data);
  return resp.data;
}

export async function deleteManagementReview(id: string): Promise<void> {
  await client.delete(`/management-reviews/${id}`);
}

export async function collectData(id: string): Promise<ManagementReview> {
  const resp = await client.post(`/management-reviews/${id}/collect-data`);
  return resp.data;
}

export async function refreshData(id: string, reason?: string): Promise<ManagementReview> {
  const resp = await client.post(`/management-reviews/${id}/refresh-data`, reason ? { reason } : undefined);
  return resp.data;
}

export async function backToDraft(id: string): Promise<ManagementReview> {
  const resp = await client.post(`/management-reviews/${id}/back-to-draft`);
  return resp.data;
}

export async function startReview(id: string, snapshotId?: string): Promise<ManagementReview> {
  const resp = await client.post(`/management-reviews/${id}/start-review`, { snapshot_id: snapshotId });
  return resp.data;
}

export async function closeReview(id: string, reportVersion?: number): Promise<ManagementReview> {
  const resp = await client.post(`/management-reviews/${id}/close`, { report_version: reportVersion });
  return resp.data;
}

export async function reopenReview(id: string, reason: string): Promise<ManagementReview> {
  const resp = await client.post(`/management-reviews/${id}/reopen`, { reason });
  return resp.data;
}

export async function listOutputs(reviewId: string): Promise<ReviewOutput[]> {
  const resp = await client.get(`/management-reviews/${reviewId}/outputs`);
  return resp.data;
}

export async function createOutput(
  reviewId: string,
  data: {
    category: string; description: string; responsible_id?: string | null; due_date?: string | null;
    source_ids?: string[]; priority?: string; verification_method?: string;
  },
): Promise<ReviewOutput> {
  const resp = await client.post(`/management-reviews/${reviewId}/outputs`, data);
  return resp.data;
}

export async function updateOutput(
  reviewId: string,
  outputId: string,
  data: Record<string, unknown>,
): Promise<ReviewOutput> {
  const resp = await client.put(`/management-reviews/${reviewId}/outputs/${outputId}`, data);
  return resp.data;
}

export async function deleteOutput(reviewId: string, outputId: string): Promise<void> {
  await client.delete(`/management-reviews/${reviewId}/outputs/${outputId}`);
}

export async function verifyOutput(
  reviewId: string,
  outputId: string,
  data: {
    verification_notes: string;
    outcome: "passed" | "failed";
    evidence: { kind: "measured_result"; reference: string; period: string; numerator: number; denominator: number }[];
  },
): Promise<ReviewOutput> {
  const resp = await client.post(`/management-reviews/${reviewId}/outputs/${outputId}/verify`, data);
  return resp.data;
}

export async function generateReport(
  id: string,
  use_llm: boolean = true,
): Promise<{ report_status: "none" | "draft" | "final"; generated_report: ManagementReviewReport }> {
  const resp = await client.post(`/management-reviews/${id}/report/generate`, { use_llm });
  return resp.data;
}

export async function saveReportDraft(
  id: string,
  report: ManagementReviewReport,
): Promise<{ report_status: "none" | "draft" | "final"; generated_report: ManagementReviewReport }> {
  const resp = await client.post(`/management-reviews/${id}/report/save-draft`, { generated_report: report });
  return resp.data;
}

export async function finalizeReport(id: string, snapshotId: string, draftVersion: number): Promise<ReviewReportVersion> {
  const resp = await client.post(`/management-reviews/${id}/report/finalize`, {
    snapshot_id: snapshotId, draft_version: draftVersion,
  });
  return resp.data;
}

export async function reopenReport(id: string, reason: string, baseVersion?: number): Promise<ManagementReview> {
  const resp = await client.post(`/management-reviews/${id}/report/reopen`, { reason, base_version: baseVersion });
  return resp.data;
}

export async function listReportVersions(id: string): Promise<ReviewReportVersion[]> {
  const resp = await client.get(`/management-reviews/${id}/report/versions`);
  return resp.data;
}

export async function getReportVersion(reviewId: string, reportId: string): Promise<ReviewReportVersion> {
  const resp = await client.get(`/management-reviews/${reviewId}/report/versions/${reportId}`);
  return resp.data;
}

export async function exportReport(id: string, versionNo?: number): Promise<{ markdown: string }> {
  const resp = await client.get(`/management-reviews/${id}/report/export`, { params: { format: "markdown", version_no: versionNo } });
  return resp.data;
}

export function downloadReviewWorkbook(id: string, number: string, version: number): Promise<void> {
  return downloadExcel(`/management-reviews/${id}/report/export`, {
    format: "xlsx", version_no: String(version),
  }, `${number}-V${version}.xlsx`);
}
