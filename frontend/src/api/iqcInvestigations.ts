import client from "./client";

export interface InvestigationPreview {
  version: string;
  facts: { part: string | null; lot: string | null; inspection_date: string | null;
    observation: string | null; concession_recorded: boolean };
  records: { number: string; lot: string | null; outcome: string; is_reinspection: boolean }[];
  investigations: { number: string; href: string }[];
  gaps: string[];
  next_step: string;
  d2_draft: string | null;
  can_handoff: boolean;
}

function reviewConfig(signal: AbortSignal) {
  return { signal, params: { factory_id: localStorage.getItem("current_factory_id") || undefined } };
}

export async function prepareInvestigation(id: string, signal: AbortSignal): Promise<InvestigationPreview> {
  const response = await client.post(`/iqc/inspections/${id}/investigations/preview`, undefined, {
    ...reviewConfig(signal), timeout: 35000,
  });
  return response.data;
}

export async function confirmInvestigation(id: string, version: string, signal: AbortSignal): Promise<string> {
  const response = await client.post(`/iqc/inspections/${id}/investigations/confirm`, { version }, reviewConfig(signal));
  return response.data.d2_draft;
}

export async function handoffInvestigation(
  id: string, body: { version: string; lot_no: string; reason: string }, signal: AbortSignal,
): Promise<string> {
  const response = await client.post(`/iqc/inspections/${id}/investigations/handoff`, body, reviewConfig(signal));
  return response.data.report_id;
}
