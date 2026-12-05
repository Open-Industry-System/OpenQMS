import client from "./client";
import type {
  PPAPListResponse,
  PPAPSubmission,
  PPAPCreate,
  PPAPElement,
  PPAPElementUpdate,
  PPAPTransitionRequest,
} from "../types";

export async function listPPAPs(params: {
  page?: number;
  page_size?: number;
  status?: string;
  supplier_id?: string;
}): Promise<PPAPListResponse> {
  const res = await client.get("/ppap", { params });
  return res.data;
}

export async function getPPAP(id: string): Promise<PPAPSubmission> {
  const res = await client.get(`/ppap/${id}`);
  return res.data;
}

async function downloadPPAPFile(url: string, filename: string, params?: { revision: number }) {
  const response = await client.get<Blob>(url, { params, responseType: "blob", timeout: 60000 });
  const resource = URL.createObjectURL(response.data);
  const link = document.createElement("a");
  link.href = resource;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(resource), 0);
}

export function downloadCustomerPPAP(ppap: PPAPSubmission) {
  return downloadPPAPFile(`/ppap/${ppap.submission_id}/customer-package`, `${ppap.ppap_no}-V${ppap.revision}-customer.zip`, {
    revision: ppap.revision,
  });
}

export function downloadPPAPEvidence(element: PPAPElement) {
  return downloadPPAPFile(`/ppap/${element.submission_id}/elements/${element.element_id}/evidence`, element.evidence_filename || "evidence");
}

export async function uploadPPAPEvidence(id: string, elementId: string, file: File) {
  const body = new FormData();
  body.append("file", file);
  await client.put(`/ppap/${id}/elements/${elementId}/evidence`, body);
}

export async function createPPAP(data: PPAPCreate): Promise<PPAPSubmission> {
  const res = await client.post("/ppap", data);
  return res.data;
}

export async function updatePPAP(id: string, data: Partial<PPAPCreate>): Promise<PPAPSubmission> {
  const res = await client.put(`/ppap/${id}`, data);
  return res.data;
}

export async function updatePPAPElement(
  submissionId: string,
  elementId: string,
  data: PPAPElementUpdate,
): Promise<PPAPElement> {
  const res = await client.put(`/ppap/${submissionId}/elements/${elementId}`, data);
  return res.data;
}

export async function transitionPPAP(id: string, data: PPAPTransitionRequest, revision?: number): Promise<PPAPSubmission> {
  const res = await client.post(`/ppap/${id}/transition`, data, {
    headers: revision === undefined ? undefined : { "If-Match": `"${revision}"` },
  });
  return res.data;
}

export async function deletePPAP(id: string): Promise<void> {
  await client.delete(`/ppap/${id}`);
}
