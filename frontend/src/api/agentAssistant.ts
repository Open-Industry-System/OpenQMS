import client from "./client";
import type { QAResponse } from "./search";
import type { ProductionTrace } from "../types/erp";
import { useAuthStore } from "../store/authStore";

export interface LotInvestigation {
  inspection_id?: string | null;
  linked_report_id?: string | null;
  production?: ProductionTrace | null;
  receipt: string;
  lot_no: string;
  choices: { inspection_id: string; label: string }[];
  unknown: string[];
  checks: string[];
  followups: string[];
}

export interface LotContext {
  lot_receipt: string;
  lot_choice?: string;
}

export interface AssistantResponse extends QAResponse {
  actions?: string[];
  investigation?: LotInvestigation | null;
}

function factoryScope() {
  const factory = useAuthStore.getState().currentFactoryId;
  return factory ? { params: { factory_id: factory } } : {};
}

export async function checkLot(receipt: string, signal: AbortSignal, reportId?: string) {
  await client.post("/agent/assistant/lot/check", { receipt, ...(reportId && { report_id: reportId }) },
    { signal, ...factoryScope() });
}

export async function askAssistant(
  question: string,
  signal?: AbortSignal,
  { reportId, page, analysisUnavailable }: { reportId?: string; page?: string; analysisUnavailable?: boolean } = {},
  lot?: LotContext,
): Promise<AssistantResponse> {
  const context = reportId
    ? { report_id: reportId, ...(analysisUnavailable && { analysis_unavailable: true }) }
    : page ? { page } : {};
  const { data } = await client.post<AssistantResponse>(
    "/agent/assistant", { question, ...context, ...lot }, { signal, timeout: 125000, ...factoryScope() },
  );
  return data;
}
