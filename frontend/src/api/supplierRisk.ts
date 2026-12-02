import client from "./client";

export const riskAlertApi = {
  list: (params: Record<string, unknown>) => client.get("/supplier-risk/alerts", { params }),
  get: (id: string) => client.get(`/supplier-risk/alerts/${id}`),
  handle: (id: string, data: {
    action: string;
    note?: string;
    containment?: string;
    affected_lots?: string[];
    verification?: string;
    follow_up?: string;
    exclusion_sources?: string[];
  }) => client.post(`/supplier-risk/alerts/${id}/handle`, data),
  retryDelivery: (id: string, delivery: string) => client.post(`/supplier-risk/alerts/${id}/notifications/${delivery}/retry`),
  createScar: (id: string) => client.post(`/supplier-risk/alerts/${id}/scar`),
  createCapa: (id: string) => client.post(`/supplier-risk/alerts/${id}/capa`),
  evaluateSupplier: (supplierId: string) => client.post(`/supplier-risk/evaluate/${supplierId}`),
  evaluateAll: (params?: { product_line_code: string }) => client.post("/supplier-risk/evaluate", null, { params }),
  dashboard: (params?: Record<string, unknown>) => client.get("/supplier-risk/dashboard", { params }),
  listConfigs: () => client.get("/supplier-risk/configs"),
  updateConfig: (id: string, data: Record<string, unknown>) => client.put(`/supplier-risk/configs/${id}`, data),
  listChannels: () => client.get("/supplier-risk/channels"),
  createChannel: (data: Record<string, unknown>) => client.post("/supplier-risk/channels", data),
  updateChannel: (id: string, data: Record<string, unknown>) => client.put(`/supplier-risk/channels/${id}`, data),
  deleteChannel: (id: string) => client.delete(`/supplier-risk/channels/${id}`),
};
