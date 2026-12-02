import client from "./client";
import type { ControlPlan, ControlPlanListResponse } from "../types";

export async function listControlPlans(params: {
  page?: number;
  page_size?: number;
  product_line?: string;
}): Promise<ControlPlanListResponse> {
  const resp = await client.get("/control-plans", { params });
  return resp.data;
}

export async function getControlPlan(id: string): Promise<ControlPlan> {
  const resp = await client.get(`/control-plans/${id}`);
  return resp.data;
}

export async function downloadControlPlan(plan: ControlPlan, published: boolean) {
  const response = await client.get<Blob>(`/control-plans/${plan.cp_id}/export`, {
    params: { published }, responseType: "blob",
  });
  const disposition = response.headers["content-disposition"] as string | undefined;
  const encodedName = disposition?.match(/filename\*=UTF-8''([^;]+)/i)?.[1];
  const filename = encodedName ? decodeURIComponent(encodedName) : `${plan.document_no}.md`;
  const resource = URL.createObjectURL(response.data);
  const link = document.createElement("a");
  link.href = resource;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(resource), 0);
}

export async function createControlPlan(data: {
  title: string;
  document_no: string;
  fmea_ref_id?: string;
  product_line_code?: string;
  phase?: string;
  part_no?: string;
  part_name?: string;
  contact_info?: string;
  drawing_rev?: string;
  org_factory?: string;
  core_group?: string;
}): Promise<ControlPlan> {
  const resp = await client.post("/control-plans", data);
  return resp.data;
}

export async function updateControlPlan(
  id: string,
  data: {
    title?: string;
    fmea_ref_id?: string;
    product_line_code?: string;
    phase?: string;
    part_no?: string;
    part_name?: string;
    contact_info?: string;
    drawing_rev?: string;
    org_factory?: string;
    core_group?: string;
    items?: ControlPlan["items"];
    lock_version?: number;
    confirmed_latest_lock_version?: number;
  }
): Promise<ControlPlan> {
  const resp = await client.put(`/control-plans/${id}`, data);
  return resp.data;
}

export async function deleteControlPlan(id: string): Promise<{ message: string }> {
  const resp = await client.delete(`/control-plans/${id}`);
  return resp.data;
}

export async function importFromFMEA(
  id: string,
  fmeaId: string,
  stepNos?: string[]
): Promise<{ imported_count: number }> {
  const resp = await client.post(`/control-plans/${id}/import-from-fmea`, {
    fmea_id: fmeaId,
    step_nos: stepNos,
  });
  return resp.data;
}

export async function checkStaleItems(
  id: string
): Promise<{
  stale_items: Array<{
    item_id: string;
    step_no: string;
    status: string;
    diff_fields: string[];
  }>;
}> {
  const resp = await client.get(`/control-plans/${id}/stale-check`);
  return resp.data;
}

export async function approveControlPlan(id: string): Promise<ControlPlan> {
  const resp = await client.post(`/control-plans/${id}/approve`);
  return resp.data;
}

export async function submitControlPlan(id: string): Promise<ControlPlan> {
  const resp = await client.post(`/control-plans/${id}/submit`);
  return resp.data;
}

export async function reviseControlPlan(id: string, reason: string): Promise<ControlPlan> {
  const resp = await client.post(`/control-plans/${id}/revise`, { reason });
  return resp.data;
}

export async function returnControlPlan(id: string, reason: string): Promise<ControlPlan> {
  const resp = await client.post(`/control-plans/${id}/return`, { reason });
  return resp.data;
}

// ─── CSR Sync ───

export async function syncCSRToControlPlan(planId: string, customerIds: string[]): Promise<ControlPlan> {
  const resp = await client.post(`/control-plans/${planId}/sync-csr`, { customer_ids: customerIds });
  return resp.data;
}
