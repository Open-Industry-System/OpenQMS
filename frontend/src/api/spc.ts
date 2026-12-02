import client from "./client";
import type {
  InspectionCharacteristic,
  InspectionCharacteristicListResponse,
  CreateICRequest,
  SampleBatch,
  ChartDataResponse,
  CapabilityResponse,
  SPCAlarm,
  SPCAlarmListResponse,
  ControlLimitSnapshot,
  FMEAMatchResponse,
  SPCReactionContext,
  SPCReactionInput,
  SPCMeasurementSource,
} from "../types/spc";

export async function listSPCMeasurementSources(productLine: string): Promise<SPCMeasurementSource[]> {
  return (await client.get("/spc/measurement-sources", { params: { product_line: productLine } })).data;
}

export async function listInspectionCharacteristics(params: {
  page?: number;
  page_size?: number;
  product_line?: string;
  factory_id?: string;
  process_name?: string;
  abnormal?: boolean;
}): Promise<InspectionCharacteristicListResponse> {
  const resp = await client.get("/spc/inspection-characteristics", { params });
  return resp.data;
}

export async function getInspectionCharacteristic(id: string): Promise<InspectionCharacteristic> {
  const resp = await client.get(`/spc/inspection-characteristics/${id}`);
  return resp.data;
}

export async function createInspectionCharacteristic(data: CreateICRequest): Promise<InspectionCharacteristic> {
  const resp = await client.post("/spc/inspection-characteristics", data);
  return resp.data;
}

export async function updateInspectionCharacteristic(
  id: string,
  data: Partial<CreateICRequest>
): Promise<InspectionCharacteristic> {
  const resp = await client.put(`/spc/inspection-characteristics/${id}`, data);
  return resp.data;
}

export async function deleteInspectionCharacteristic(id: string): Promise<{ message: string }> {
  const resp = await client.delete(`/spc/inspection-characteristics/${id}`);
  return resp.data;
}

export async function lockControlLimits(id: string, locked: boolean): Promise<InspectionCharacteristic> {
  const resp = await client.post(`/spc/inspection-characteristics/${id}/lock-limits`, { locked });
  return resp.data;
}

export async function addSampleBatch(
  id: string,
  data: {
    batch_no: string;
    sampled_at: string;
    values?: number[];
    inspected_count?: number;
    defect_count?: number;
    sample_record_id?: string;
  }
): Promise<SampleBatch> {
  const resp = await client.post(`/spc/inspection-characteristics/${id}/samples`, data);
  return resp.data;
}

export async function getSPCSample(chartId: string, batchId: string): Promise<SampleBatch> {
  return (await client.get(`/spc/inspection-characteristics/${chartId}/samples/${batchId}`)).data;
}

export async function correctSPCSample(chartId: string, batchId: string, data: {
  reason: string; values?: number[]; inspected_count?: number; defect_count?: number;
}): Promise<SampleBatch> {
  return (await client.post(`/spc/inspection-characteristics/${chartId}/samples/${batchId}/corrections`, data)).data;
}

export async function getSPCReaction(alarmId: string): Promise<SPCReactionContext> {
  return (await client.get(`/spc/alarms/${alarmId}/reaction`)).data;
}

export async function recordSPCReaction(alarmId: string, data: SPCReactionInput): Promise<SPCAlarm> {
  return (await client.post(`/spc/alarms/${alarmId}/reaction`, data)).data;
}

export async function closeSPCAlarm(alarmId: string, reactionVersion: number, reason: string): Promise<SPCAlarm> {
  return (await client.post(`/spc/alarms/${alarmId}/close`, { reaction_version: reactionVersion, reason })).data;
}

export async function getSnapshots(icId: string): Promise<ControlLimitSnapshot[]> {
  const resp = await client.get(`/spc/inspection-characteristics/${icId}/snapshots`);
  return resp.data;
}

export async function activateSnapshot(icId: string, snapshotId: string, reason: string): Promise<ControlLimitSnapshot> {
  const resp = await client.patch(`/spc/inspection-characteristics/${icId}/snapshots/${snapshotId}/activate`, null, {
    params: { change_reason: reason },
  });
  return resp.data;
}

export async function getChartData(id: string): Promise<ChartDataResponse> {
  const resp = await client.get(`/spc/inspection-characteristics/${id}/chart-data`);
  return resp.data;
}

export async function getCapability(id: string): Promise<CapabilityResponse> {
  const resp = await client.get(`/spc/inspection-characteristics/${id}/capability`);
  return resp.data;
}

export async function downloadSPCReport(id: string): Promise<void> {
  const { data } = await client.get<Blob>(`/spc/inspection-characteristics/${id}/report`, { responseType: "blob" });
  const url = URL.createObjectURL(data);
  const link = document.createElement("a");
  link.href = url;
  link.download = `spc-${id}.md`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

export async function listAlarms(
  id: string,
  params: { page?: number; page_size?: number }
): Promise<SPCAlarmListResponse> {
  const resp = await client.get(`/spc/inspection-characteristics/${id}/alarms`, { params });
  return resp.data;
}

export async function acknowledgeAlarm(alarmId: string): Promise<SPCAlarm> {
  const resp = await client.post(`/spc/alarms/${alarmId}/acknowledge`);
  return resp.data;
}

export async function createCAPAFromAlarm(alarmId: string): Promise<{ capa_id: string; document_number: string }> {
  const resp = await client.post(`/spc/alarms/${alarmId}/create-capa`);
  return resp.data;
}

export async function getFMEAMatchRecommendations(
  alarmId: string,
  force: boolean = false
): Promise<FMEAMatchResponse> {
  const resp = await client.get(`/spc/alarms/${alarmId}/fmea-recommendations`, {
    params: { force }
  });
  return resp.data;
}

export async function confirmFMEAAssociation(
  alarmId: string,
  fmeaId: string,
  nodeId: string
): Promise<{ success: boolean }> {
  const resp = await client.post(`/spc/alarms/${alarmId}/confirm-fmea`, {
    fmea_id: fmeaId,
    node_id: nodeId
  });
  return resp.data;
}

import { downloadExcel, uploadExcel, type ImportResult } from "../utils/excel";

export async function downloadSampleImportTemplate(icId: string): Promise<void> {
  await downloadExcel(`/spc/inspection-characteristics/${icId}/samples/import-template`, {}, `spc_samples_template.xlsx`);
}

export async function importSamples(icId: string, file: File): Promise<ImportResult> {
  return uploadExcel(`/spc/inspection-characteristics/${icId}/samples/import`, file);
}
