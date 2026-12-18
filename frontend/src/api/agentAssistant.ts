import client from "./client";
import type { QAResponse } from "./search";

export interface AssistantResponse extends QAResponse {
  actions?: string[];
}

export async function askAssistant(
  question: string,
  signal?: AbortSignal,
  { reportId, page, analysisUnavailable }: { reportId?: string; page?: string; analysisUnavailable?: boolean } = {},
): Promise<AssistantResponse> {
  const context = reportId
    ? { report_id: reportId, ...(analysisUnavailable && { analysis_unavailable: true }) }
    : page ? { page } : {};
  const { data } = await client.post<AssistantResponse>(
    "/agent/assistant", { question, ...context }, { signal, timeout: 125000 },
  );
  return data;
}
