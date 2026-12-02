import client from "./client";
import type { FMEADocument, FMEAListResponse, GraphData } from "../types";

export interface RecommendationAdoption {
  field_id: string;
  recommendation_id: string;
  source: string;
  stage_index: number;
  adopted_text: string;
}

export async function listFMEAs(params: {
  page?: number;
  page_size?: number;
  status?: string;
  product_line?: string;
  high_rpn?: boolean;
  pending?: boolean;
  fmea_type?: "PFMEA" | "DFMEA";
  search?: string;
}, signal?: AbortSignal): Promise<FMEAListResponse> {
  const resp = await client.get("/fmea", { params, signal });
  return resp.data;
}

export async function getFMEA(id: string, signal?: AbortSignal): Promise<FMEADocument> {
  const resp = await client.get(`/fmea/${id}`, ...(signal ? [{ signal }] as const : [] as const));
  return resp.data;
}

export async function createFMEA(data: {
  title: string;
  document_no: string;
  fmea_type: string;
}): Promise<FMEADocument> {
  const resp = await client.post("/fmea", data);
  return resp.data;
}

export async function updateFMEA(
  id: string,
  data: {
    title?: string;
    graph_data?: GraphData;
    lock_version?: number;
    confirmed_latest_lock_version?: number;
    adoptions?: RecommendationAdoption[];
  }
): Promise<FMEADocument> {
  const resp = await client.put(`/fmea/${id}`, data);
  return resp.data;
}

export async function transitionFMEA(
  id: string,
  target_status: string,
  reason?: string,
): Promise<FMEADocument> {
  const resp = await client.post(`/fmea/${id}/transition`, { target_status, reason });
  return resp.data;
}

export async function deleteFMEA(id: string): Promise<void> {
  await client.delete(`/fmea/${id}`);
}
