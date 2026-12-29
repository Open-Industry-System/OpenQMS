import client from "./client";
import type { QualityGoal, QualityGoalListResponse, QualityGoalPeriodResult } from "../types";

export async function listQualityGoals(params: {
  page?: number;
  page_size?: number;
  level?: number;
  product_line?: string;
  status?: string;
  period?: string;
}): Promise<QualityGoalListResponse> {
  const resp = await client.get("/quality-goals", { params });
  return resp.data;
}

export async function getQualityGoal(id: string): Promise<QualityGoal> {
  const resp = await client.get(`/quality-goals/${id}`);
  return resp.data;
}

export async function createQualityGoal(data: {
  parent_id?: string | null;
  level: number;
  product_line_code?: string | null;
  name: string;
  target_value: string;
  unit: string;
  period: string;
  owner_id: string;
  description?: string | null;
}): Promise<QualityGoal> {
  const resp = await client.post("/quality-goals", data);
  return resp.data;
}

export async function updateQualityGoal(
  id: string,
  data: {
    name?: string;
    target_value?: string;
    actual_value?: string;
    unit?: string;
    period?: string;
    owner_id?: string;
    description?: string | null;
  }
): Promise<QualityGoal> {
  const resp = await client.put(`/quality-goals/${id}`, data);
  return resp.data;
}

export async function deleteQualityGoal(id: string): Promise<void> {
  await client.delete(`/quality-goals/${id}`);
}

export async function submitQualityGoal(id: string): Promise<QualityGoal> {
  const resp = await client.post(`/quality-goals/${id}/submit`);
  return resp.data;
}

export async function withdrawQualityGoal(id: string, version?: number): Promise<QualityGoal> {
  const resp = await client.post(`/quality-goals/${id}/withdraw`, { version });
  return resp.data;
}

export async function approveQualityGoal(id: string, version?: number): Promise<QualityGoal> {
  const resp = await client.post(`/quality-goals/${id}/approve`, { version });
  return resp.data;
}

export async function rejectQualityGoal(id: string, reject_reason: string, version?: number): Promise<QualityGoal> {
  const resp = await client.post(`/quality-goals/${id}/reject`, { reject_reason, version });
  return resp.data;
}

export async function archiveQualityGoal(id: string): Promise<QualityGoal> {
  const resp = await client.post(`/quality-goals/${id}/archive`);
  return resp.data;
}

export async function updateActualValue(id: string, actual_value: string): Promise<QualityGoal> {
  const resp = await client.post(`/quality-goals/${id}/actual-value`, { actual_value });
  return resp.data;
}

export async function getQualityGoalStats(): Promise<{ total: number; active: number; pending: number; achieved: number }> {
  const resp = await client.get("/quality-goals/stats");
  return resp.data;
}

export async function getQualityGoalResult(id: string, period: string): Promise<QualityGoalPeriodResult> {
  const resp = await client.get(`/quality-goals/${id}/results/${period}`);
  return resp.data;
}

export async function calculateQualityGoalResult(id: string, period: string, asOf: string): Promise<QualityGoalPeriodResult> {
  const resp = await client.post(`/quality-goals/${id}/results/${period}/calculate`, { as_of: asOf });
  return resp.data;
}

export async function confirmQualityGoalResult(id: string, period: string, resultId: string): Promise<QualityGoalPeriodResult> {
  const resp = await client.post(`/quality-goals/${id}/results/${period}/confirm`, { result_id: resultId });
  return resp.data;
}

export async function downloadQualityGoalEvidence(goal: QualityGoal, period: string): Promise<void> {
  const response = await client.get<Blob>(`/quality-goals/${goal.goal_id}/results/${period}/export`, { responseType: "blob" });
  const resource = URL.createObjectURL(response.data);
  const link = document.createElement("a");
  link.href = resource;
  link.download = `${goal.doc_no}-${period}.xlsx`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(resource), 1000);
}
