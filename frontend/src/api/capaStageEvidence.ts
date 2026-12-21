import client from "./client";

interface ExecutionDetails {
  verification_id: string;
  owner_id: string;
  planned_date: string;
  process_step: string;
  verification_method: string;
}

export type CorrectiveActionInput = ExecutionDetails & (
  | { description: string; measure_id?: never; expected_measure_version?: never }
  | { measure_id: string; expected_measure_version: string; description?: never }
);

export interface CorrectiveActionRecord extends ExecutionDetails {
  description?: string;
  measure_id?: string;
  action_id: string;
  cause?: string;
  created_at: string;
}

export interface EffectivenessCriteria {
  minimum_lots: number;
  minimum_sample_per_lot: number;
  max_nonconforming_per_lot: number;
  part_no: string;
  spec_revision: string;
  process_step: string;
  diameter_lower_mm: number;
  diameter_upper_mm: number;
}

export interface EffectivenessLot {
  lot_no: string;
  sample_qty: number;
  nonconforming_qty: number;
  measured_at: string;
  part_no: string;
  spec_revision: string;
  process_step: string;
  first_article_diameter_mm: number | null;
  reference: string;
}

export interface EffectivenessVerificationInput {
  implemented_at: string;
  implementation_references: string[];
  criteria: EffectivenessCriteria;
  lots: EffectivenessLot[];
}

export interface EffectivenessVerificationRecord extends EffectivenessVerificationInput {
  verification_id: string;
  result: "passed" | "failed";
  issues: string[];
  recorded_at: string;
}

export const listCorrectiveActions = async (capaId: string, signal?: AbortSignal) =>
  (await client.get<{ items: CorrectiveActionRecord[] }>(`/capa/${capaId}/corrective-actions`, { signal })).data.items;

export const recordCorrectiveAction = async (capaId: string, input: CorrectiveActionInput, signal?: AbortSignal) =>
  (await client.post<CorrectiveActionRecord>(`/capa/${capaId}/corrective-actions`, input, { signal })).data;

export const listEffectivenessVerifications = async (capaId: string) =>
  (await client.get<{ items: EffectivenessVerificationRecord[] }>(`/capa/${capaId}/effectiveness-verifications`)).data.items;

export const recordEffectivenessVerification = async (capaId: string, input: EffectivenessVerificationInput) =>
  (await client.post<EffectivenessVerificationRecord>(`/capa/${capaId}/effectiveness-verifications`, input)).data;
