import client from "./client";
import type {
  APQPListResponse,
  APQPProject,
  APQPProjectCreate,
  APQPProjectUpdate,
  APQPGateTransition,
  APQPProjectStats,
} from "../types";

export async function listAPQPProjects(params: {
  page?: number;
  page_size?: number;
  project_status?: string;
  current_phase?: number;
}): Promise<APQPListResponse> {
  const res = await client.get("/apqp-projects", { params });
  return res.data;
}

export async function getAPQPProject(id: string): Promise<APQPProject> {
  const res = await client.get(`/apqp-projects/${id}`);
  return res.data;
}

export async function createAPQPProject(data: APQPProjectCreate): Promise<APQPProject> {
  const res = await client.post("/apqp-projects", data);
  return res.data;
}

export async function updateAPQPProject(id: string, data: APQPProjectUpdate): Promise<APQPProject> {
  const res = await client.put(`/apqp-projects/${id}`, data);
  return res.data;
}

export async function transitionAPQPProject(
  id: string,
  data: APQPGateTransition,
  factoryId: string,
  reviewToken?: string,
): Promise<APQPProject> {
  const res = await client.post(`/apqp-projects/${id}/transition`, data, {
    params: { factory_id: factoryId },
    headers: reviewToken ? { "If-Match": `"${reviewToken}"` } : undefined,
  });
  return res.data;
}

export async function downloadAPQPReport(project: APQPProject): Promise<void> {
  const response = await client.get<Blob>(`/apqp-projects/${project.project_id}/report`, { responseType: "blob" });
  const url = URL.createObjectURL(response.data);
  const link = document.createElement("a");
  link.href = url;
  link.download = `${project.project_code}.md`;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export async function getAPQPProjectStats(): Promise<APQPProjectStats> {
  const res = await client.get("/apqp-projects/stats");
  return res.data;
}
