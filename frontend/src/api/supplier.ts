import client from "./client";
import { downloadExcel, uploadExcel, type ImportResult } from "../utils/excel";
import type {
  Supplier,
  SupplierSupplyScope,
  SupplierListResponse,
  SupplierCertification,
  SupplierEvaluation,
  SupplierStats,
  SupplierExpiryAlert,
  QualityDashboardResponse,
  SupplierQualityDetailResponse,
  SupplierCompareResponse,
} from "../types";

export async function getSupplierStats(): Promise<SupplierStats> {
  const resp = await client.get("/suppliers/stats");
  return resp.data;
}

export async function getExpiryAlerts(days = 90): Promise<SupplierExpiryAlert[]> {
  const resp = await client.get("/suppliers/expiry-alerts", { params: { days } });
  return resp.data;
}

export async function listSuppliers(params?: Record<string, unknown>): Promise<SupplierListResponse> {
  const resp = await client.get("/suppliers", { params });
  return resp.data;
}

export async function createSupplier(
  data: Pick<Supplier, "name" | "short_name"> & Partial<Supplier>
): Promise<Supplier> {
  const resp = await client.post("/suppliers", data);
  return resp.data;
}

export async function getSupplier(id: string): Promise<Supplier> {
  const resp = await client.get(`/suppliers/${id}`);
  return resp.data;
}

export async function updateSupplier(id: string, data: Partial<Supplier>): Promise<Supplier> {
  const resp = await client.put(`/suppliers/${id}`, data);
  return resp.data;
}

export async function deleteSupplier(id: string): Promise<void> {
  await client.delete(`/suppliers/${id}`);
}

function decisionHeaders(updatedAt?: string) {
  return updatedAt ? { "If-Match": `"${updatedAt}"` } : undefined;
}

export async function approveSupplier(id: string, data: {
  approval_scope: SupplierSupplyScope;
  supplier_selection: Record<string, string>;
}, updatedAt?: string): Promise<Supplier> {
  const resp = await client.post(`/suppliers/${id}/approve`, data, { headers: decisionHeaders(updatedAt) });
  return resp.data;
}

export async function rejectSupplier(id: string, reason: string, updatedAt?: string): Promise<Supplier> {
  const resp = await client.post(`/suppliers/${id}/reject`, null, { params: { reason }, headers: decisionHeaders(updatedAt) });
  return resp.data;
}

export async function confirmApproved(id: string, data: {
  approval_scope: SupplierSupplyScope;
  audit_plan_id: string;
  ppap_submission_id: string;
  supplier_selection?: Record<string, string>;
  required_certifications?: Array<{ cert_id: string; manufacturing_site: string; activity_scope?: string }>;
}, updatedAt?: string): Promise<Supplier> {
  const resp = await client.post(`/suppliers/${id}/confirm-approved`, data, { headers: decisionHeaders(updatedAt) });
  return resp.data;
}

export async function suspendSupplier(id: string, reason: string, data?: {
  supply_scope: SupplierSupplyScope;
  effective_at: string;
  in_transit_disposition: string;
}, updatedAt?: string): Promise<Supplier> {
  const resp = await client.post(`/suppliers/${id}/suspend`, data, { params: { reason }, headers: decisionHeaders(updatedAt) });
  return resp.data;
}

export async function reinstateSupplier(id: string, data: { scar_id: string; monitoring_plan: string }, updatedAt?: string): Promise<Supplier> {
  const resp = await client.post(`/suppliers/${id}/reinstate`, data, { headers: decisionHeaders(updatedAt) });
  return resp.data;
}

export async function listCertifications(supplierId: string): Promise<SupplierCertification[]> {
  const resp = await client.get(`/suppliers/${supplierId}/certifications`);
  return resp.data.items;
}

export async function createCertification(
  supplierId: string,
  data: Omit<SupplierCertification, "cert_id" | "supplier_id" | "created_at" | "file_url">
): Promise<SupplierCertification> {
  const resp = await client.post(`/suppliers/${supplierId}/certifications`, data);
  return resp.data;
}

export async function updateCertification(
  supplierId: string,
  certId: string,
  data: Partial<SupplierCertification>
): Promise<SupplierCertification> {
  const resp = await client.put(`/suppliers/${supplierId}/certifications/${certId}`, data);
  return resp.data;
}

export async function deleteCertification(supplierId: string, certId: string): Promise<void> {
  await client.delete(`/suppliers/${supplierId}/certifications/${certId}`);
}

export async function listEvaluations(supplierId: string): Promise<SupplierEvaluation[]> {
  const resp = await client.get(`/suppliers/${supplierId}/evaluations`);
  return resp.data.items;
}

export async function createEvaluation(
  supplierId: string,
  data: Pick<SupplierEvaluation, "eval_period" | "eval_type" | "quality_score" | "delivery_score" | "service_score"
    | "capa_count" | "finding_count" | "premium_freight_count" | "customer_disruption_count" | "notes" | "source_type" | "source_id">
    & { status: "draft" | "pending_review"; idempotency_key?: string }
): Promise<SupplierEvaluation> {
  const resp = await client.post(`/suppliers/${supplierId}/evaluations`, data);
  return resp.data;
}

export async function decideSupplierEvaluation(supplierId: string, evaluationId: string, data: {
  action: "submit" | "approve" | "return"; version: number; reason?: string;
}): Promise<SupplierEvaluation> {
  const resp = await client.post(`/suppliers/${supplierId}/evaluations/${evaluationId}/decision`, data);
  return resp.data;
}

// ─── Quality Dashboard ───

export async function getQualityDashboard(params?: {
  start_date?: string;
  end_date?: string;
  product_line_code?: string;
  part_no?: string;
}): Promise<QualityDashboardResponse> {
  const resp = await client.get("/suppliers/quality/dashboard", { params });
  return resp.data;
}

export async function getSupplierQualityDetail(
  supplierId: string,
  params?: { start_date?: string; end_date?: string }
): Promise<SupplierQualityDetailResponse> {
  const resp = await client.get(`/suppliers/quality/supplier/${supplierId}`, { params });
  return resp.data;
}

export async function getSupplierCompare(
  supplierIds: string[],
  params?: { start_date?: string; end_date?: string }
): Promise<SupplierCompareResponse> {
  const resp = await client.get("/suppliers/quality/compare", {
    params: { supplier_ids: supplierIds.join(","), ...params },
  });
  return resp.data;
}

export async function exportQualityDashboard(params?: {
  start_date?: string;
  end_date?: string;
  product_line_code?: string;
}): Promise<void> {
  const resp = await client.get("/suppliers/quality/export", {
    params,
    responseType: "blob",
  });
  const url = window.URL.createObjectURL(new Blob([resp.data]));
  const link = document.createElement("a");
  link.href = url;
  link.setAttribute("download", `supplier_quality_${new Date().toISOString().split("T")[0]}.xlsx`);
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.URL.revokeObjectURL(url);
}

export async function exportSuppliers(params?: Record<string, string | undefined>): Promise<void> {
  await downloadExcel("/suppliers/export", params || {}, `suppliers_${new Date().toISOString().split("T")[0]}.xlsx`);
}

export async function downloadSupplierImportTemplate(): Promise<void> {
  await downloadExcel("/suppliers/import-template", {}, "supplier_import_template.xlsx");
}

export async function importSuppliers(file: File): Promise<ImportResult> {
  return uploadExcel("/suppliers/import", file);
}
