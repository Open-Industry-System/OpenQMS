import client from "./client";
import type {
  Customer,
  CustomerComplaint,
  CustomerComplaintDetail,
  ComplaintCloseInput,
  ComplaintDelivery,
  ComplaintEvidenceInput,
  ComplaintReplyInput,
  CustomerListResponse,
  CustomerQualityDashboard,
  CustomerSummary,
  ComplaintListResponse,
  RMAAuthorizationInput,
  RMADetail,
  RMAReceiptInput,
  RMARecord,
  RMARecordListResponse,
} from "../types";

export type CustomerCreatePayload = Pick<Customer, "customer_code" | "name"> &
  Partial<Omit<Customer, "customer_id" | "customer_code" | "name" | "created_by" | "created_at" | "updated_at">>;
export type CustomerUpdatePayload = Partial<CustomerCreatePayload>;

export type ComplaintCreatePayload = Omit<
  CustomerComplaint,
  "complaint_id" | "created_by" | "created_at" | "updated_at" | "closed_at" | "supplier_id"
> & {
  supplier_id?: string | null;
  customer_site?: string;
  customer_case_no?: string;
  product_revision?: string;
  received_at?: string;
  prior_complaint_id?: string;
  source?: { channel: "email" | "manual" | "portal" | "telephone"; reference: string };
};
export type ComplaintUpdatePayload = Partial<ComplaintCreatePayload> & {
  confirmed_serial_numbers?: string[];
  confirmation_evidence_ref?: string;
  confirmation_origin?: "incoming" | "field";
  confirmed_shipment_ids?: Record<string, string>;
};

export type RMARecordCreatePayload = Omit<
  RMARecord,
  "rma_id" | "created_by" | "created_at" | "updated_at" | "closed_at"
> & { product_revision?: string; customer_site?: string };
export type RMARecordUpdatePayload = Partial<RMARecordCreatePayload> & { closed_at?: string | null };
export type RMAClosurePayload = {
  received_qty: number;
  receipt_reference: string;
  disposed_qty: number;
  disposition_reference: string;
  conclusion: string;
};

export type RMACancellationPayload = { reason: string; customer_evidence_ref: string; logistics_evidence_ref: string };
export type RMAEvidenceOperation =
  | "quarantine" | "inventory-acknowledgements" | "lab-transfers" | "analysis"
  | `analysis/${string}/deliveries` | "responsibility-decisions"
  | "disposition-approvals" | "dispositions" | "compensation-records";

export async function listCustomers(params: {
  page?: number;
  page_size?: number;
  q?: string;
  segment?: string;
}): Promise<CustomerListResponse> {
  const resp = await client.get("/customers", { params });
  return resp.data;
}

export async function getCustomer(id: string): Promise<Customer> {
  const resp = await client.get(`/customers/${id}`);
  return resp.data;
}

export async function createCustomer(data: CustomerCreatePayload): Promise<Customer> {
  const resp = await client.post("/customers", data);
  return resp.data;
}

export async function updateCustomer(id: string, data: CustomerUpdatePayload): Promise<Customer> {
  const resp = await client.put(`/customers/${id}`, data);
  return resp.data;
}

export async function getCustomerSummary(
  id: string,
  params?: { product_line?: string; date_from?: string; date_to?: string; shipment_qty?: number }
): Promise<CustomerSummary> {
  const resp = await client.get(`/customers/${id}/summary`, { params });
  return resp.data;
}

export async function listComplaints(params: {
  page?: number;
  page_size?: number;
  product_line?: string;
  customer_id?: string;
  status?: string;
  severity?: string;
  overdue?: boolean;
  assignee_id?: string;
}): Promise<ComplaintListResponse> {
  const resp = await client.get("/customer-complaints", { params });
  return resp.data;
}

export async function getComplaint(id: string): Promise<CustomerComplaintDetail> {
  const resp = await client.get(`/customer-complaints/${id}`);
  return resp.data;
}

export async function createComplaint(data: ComplaintCreatePayload): Promise<CustomerComplaint> {
  const resp = await client.post("/customer-complaints", data);
  return resp.data;
}

export async function updateComplaint(
  id: string,
  data: ComplaintUpdatePayload
): Promise<CustomerComplaint> {
  const resp = await client.put(`/customer-complaints/${id}`, data);
  return resp.data;
}

export async function startComplaintInvestigation(id: string): Promise<CustomerComplaint> {
  const resp = await client.post(`/customer-complaints/${id}/start-investigation`);
  return resp.data;
}

export async function markComplaintResponded(id: string): Promise<CustomerComplaint> {
  const resp = await client.post(`/customer-complaints/${id}/mark-responded`);
  return resp.data;
}

export type ComplaintWithdrawal = { reason: string; customer_evidence_ref: string };

export async function cancelComplaint(id: string, payload: ComplaintWithdrawal): Promise<CustomerComplaint> {
  const resp = await client.post(`/customer-complaints/${id}/cancel`, payload);
  return resp.data;
}

export async function reopenComplaint(id: string, payload: ComplaintWithdrawal & { new_serial_numbers: string[] }): Promise<CustomerComplaintDetail> {
  const resp = await client.post(`/customer-complaints/${id}/reopen`, payload);
  return resp.data;
}

export async function recordComplaintShipmentNotice(id: string, payload: Record<string, unknown>) {
  await client.post(`/customer-complaints/${id}/shipment-notifications`, payload);
}

export async function scheduleComplaintReplies(id: string, payload: Record<string, unknown>) {
  await client.post(`/customer-complaints/${id}/schedule-replies`, payload);
}

export async function closeComplaint(id: string, evidence: ComplaintCloseInput): Promise<CustomerComplaintDetail> {
  const resp = await client.post(`/customer-complaints/${id}/close`, evidence);
  return resp.data;
}

export async function recordComplaintReply(id: string, payload: ComplaintReplyInput, requestKey: string): Promise<void> {
  await client.post(`/customer-complaints/${id}/replies`, payload, { headers: { "Idempotency-Key": requestKey } });
}

export async function recordComplaintReceipt(id: string, payload: ComplaintDelivery & { version: number }): Promise<void> {
  await client.post(`/customer-complaints/${id}/reply-receipts`, payload);
}

export async function recordComplaintEvidence(id: string, payload: ComplaintEvidenceInput): Promise<void> {
  await client.post(`/customer-complaints/${id}/closure-evidence`, payload);
}

export async function linkComplaintCAPA(id: string, capa_ref_id: string): Promise<CustomerComplaint> {
  const resp = await client.post(`/customer-complaints/${id}/link-capa`, null, {
    params: { capa_ref_id },
  });
  return resp.data;
}

export async function createCAPAFromComplaint(
  id: string,
  document_no: string
): Promise<CustomerComplaint> {
  const resp = await client.post(`/customer-complaints/${id}/create-capa`, null, {
    params: { document_no },
  });
  return resp.data;
}

export async function linkComplaintFMEA(id: string, fmea_ref_id: string): Promise<CustomerComplaint> {
  const resp = await client.post(`/customer-complaints/${id}/link-fmea`, null, {
    params: { fmea_ref_id },
  });
  return resp.data;
}

export async function listRMARecords(params: {
  page?: number;
  page_size?: number;
  product_line?: string;
  customer_id?: string;
  complaint_id?: string;
  status?: string;
  responsibility?: string;
  assignee_id?: string;
}): Promise<RMARecordListResponse> {
  const resp = await client.get("/rma-records", { params });
  return resp.data;
}

export async function getRMARecord(id: string): Promise<RMADetail> {
  const resp = await client.get(`/rma-records/${id}`);
  return resp.data;
}

export async function approveRMAAuthorization(id: string, payload: RMAAuthorizationInput) {
  await client.post(`/rma-records/${id}/authorizations`, payload);
}

export async function receiveRMAGoods(id: string, payload: RMAReceiptInput) {
  await client.post(`/rma-records/${id}/receipts`, payload, {
    headers: { "Idempotency-Key": payload.receipt_reference },
  });
}

export async function recordRMAEvidence(id: string, operation: RMAEvidenceOperation, payload: Record<string, unknown>) {
  await client.post(`/rma-records/${id}/${operation}`, payload);
}

export async function downloadCustomerCloseout(collection: "customer-complaints" | "rma-records", id: string, number: string) {
  const response = await client.get<Blob>(`/${collection}/${id}/closeout-report`, {
    params: { format: "xlsx" },
    responseType: "blob",
  });
  const objectUrl = URL.createObjectURL(response.data);
  const link = document.createElement("a");
  link.href = objectUrl;
  link.download = `${number}-closeout.xlsx`;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
}

export async function createRMARecord(data: RMARecordCreatePayload): Promise<RMARecord> {
  const resp = await client.post("/rma-records", data);
  return resp.data;
}

export async function updateRMARecord(id: string, data: RMARecordUpdatePayload): Promise<RMARecord> {
  const resp = await client.put(`/rma-records/${id}`, data);
  return resp.data;
}

export async function startRMAAnalysis(id: string): Promise<RMARecord> {
  const resp = await client.post(`/rma-records/${id}/start-analysis`);
  return resp.data;
}

export async function markRMAActionPending(id: string): Promise<RMARecord> {
  const resp = await client.post(`/rma-records/${id}/mark-action-pending`);
  return resp.data;
}

export async function cancelRMA(id: string, payload: RMACancellationPayload): Promise<RMARecord> {
  const resp = await client.post(`/rma-records/${id}/cancel`, payload);
  return resp.data;
}

export async function closeRMA(id: string, payload: RMAClosurePayload | Pick<RMAClosurePayload, "conclusion">): Promise<RMARecord> {
  const resp = await client.post(`/rma-records/${id}/close`, payload);
  return resp.data;
}

export async function linkRMAComplaint(id: string, complaint_id: string): Promise<RMARecord> {
  const resp = await client.post(`/rma-records/${id}/link-complaint`, null, {
    params: { complaint_id },
  });
  return resp.data;
}

export async function linkRMACAPA(id: string, capa_ref_id: string): Promise<RMARecord> {
  const resp = await client.post(`/rma-records/${id}/link-capa`, null, {
    params: { capa_ref_id },
  });
  return resp.data;
}

export async function linkRMAFMEA(id: string, fmea_ref_id: string): Promise<RMARecord> {
  const resp = await client.post(`/rma-records/${id}/link-fmea`, null, {
    params: { fmea_ref_id },
  });
  return resp.data;
}

export async function getCustomerQualityDashboard(params?: {
  product_line?: string;
  customer_id?: string;
  date_from?: string;
  date_to?: string;
  shipment_qty?: number;
}): Promise<CustomerQualityDashboard> {
  const resp = await client.get("/customer-quality/dashboard", { params });
  return resp.data;
}

export async function getCustomerTrend(
  customer_id: string,
  params?: { product_line?: string; date_from?: string; date_to?: string; shipment_qty?: number }
): Promise<CustomerQualityDashboard["trend"]> {
  const resp = await client.get(`/customer-quality/customers/${customer_id}/trend`, { params });
  return resp.data;
}

// ─── SCAR creation from complaint / RMA ───

export async function createSCARFromComplaint(
  complaintId: string,
  data: {
    supplier_id?: string;
    description?: string;
    requested_action?: string;
    due_date?: string;
  }
): Promise<{ scar_id: string; scar_no: string }> {
  const resp = await client.post(`/customer-complaints/${complaintId}/create-scar`, data);
  return resp.data;
}

export async function createSCARFromRMA(
  rmaId: string,
  data: {
    supplier_id?: string;
    description?: string;
    requested_action?: string;
    due_date?: string;
  }
): Promise<{ scar_id: string; scar_no: string }> {
  const resp = await client.post(`/rma-records/${rmaId}/create-scar`, data);
  return resp.data;
}

// ─── Shipment records ───

export async function listShipments(customerId: string, params?: { page?: number; page_size?: number }) {
  const resp = await client.get(`/customers/${customerId}/shipments`, { params });
  return resp.data;
}

export async function createShipment(customerId: string, data: Record<string, unknown>) {
  const resp = await client.post(`/customers/${customerId}/shipments`, data);
  return resp.data;
}

export async function updateShipment(customerId: string, shipmentId: string, data: Record<string, unknown>) {
  const resp = await client.put(`/customers/${customerId}/shipments/${shipmentId}`, data);
  return resp.data;
}

export async function deleteShipment(customerId: string, shipmentId: string) {
  await client.delete(`/customers/${customerId}/shipments/${shipmentId}`);
}
