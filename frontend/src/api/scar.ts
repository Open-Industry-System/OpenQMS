import client from "./client";
import { downloadExcel } from "../utils/excel";
import type {
  SCARListResponse,
  SupplierSCAR,
  SCARCreate,
  SCARUpdate,
  SCARTransitionRequest,
  SCARLinkCAPARequest,
  SCARDeliveryState,
} from "../types";

export async function listSCARs(params: {
  page?: number;
  page_size?: number;
  status?: string;
  supplier_id?: string;
  source_type?: string;
}): Promise<SCARListResponse> {
  const res = await client.get("/scars", { params });
  return res.data;
}

export async function getSCAR(id: string): Promise<SupplierSCAR> {
  const res = await client.get(`/scars/${id}`);
  return res.data;
}

export function downloadSCARReport(id: string, scarNo: string): Promise<void> {
  return downloadExcel(`/scars/${id}/report`, { format: "xlsx" }, `${scarNo}.xlsx`);
}

export async function createSCAR(data: SCARCreate): Promise<SupplierSCAR> {
  const res = await client.post("/scars", data);
  return res.data;
}

export async function updateSCAR(id: string, data: SCARUpdate): Promise<SupplierSCAR> {
  const res = await client.put(`/scars/${id}`, data);
  return res.data;
}

export async function recordSCARDelivery(id: string, data: {
  version: number; state: SCARDeliveryState; reference: string; recipient: string; occurred_at?: string;
}): Promise<SupplierSCAR> {
  await client.post(`/scars/${id}/deliveries`, data);
  return getSCAR(id);
}

export async function transitionSCAR(id: string, data: SCARTransitionRequest): Promise<SupplierSCAR> {
  const res = await client.post(`/scars/${id}/transition`, data, data.action === "issue" ? {
    headers: { "Idempotency-Key": `scar-${id}-issue` },
  } : undefined);
  return res.data;
}

export async function linkCAPA(id: string, data: SCARLinkCAPARequest): Promise<SupplierSCAR> {
  const res = await client.post(`/scars/${id}/link-capa`, data);
  return res.data;
}
