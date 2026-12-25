import client from "./client";
import type { ProductLine } from "../types";

export async function listProductLines(isActive?: boolean, factoryId?: string): Promise<ProductLine[]> {
  const params: Record<string, unknown> = {};
  if (isActive !== undefined) params.is_active = isActive;
  if (factoryId) params.factory_id = factoryId;
  const resp = await client.get("/product-lines", { params });
  return resp.data.items;
}

export async function listAssignmentCandidates(factoryId: string): Promise<ProductLine[]> {
  const resp = await client.get("/product-lines/assignment-candidates", { params: { factory_id: factoryId } });
  return resp.data.items;
}

export async function createProductLine(data: { code: string; name: string; product_type_code?: string | null }): Promise<ProductLine> {
  const resp = await client.post("/product-lines", data);
  return resp.data;
}

export async function updateProductLine(code: string, data: { name?: string; is_active?: boolean; product_type_code?: string | null }): Promise<ProductLine> {
  const resp = await client.put(`/product-lines/${code}`, data);
  return resp.data;
}

export async function deleteProductLine(code: string): Promise<void> {
  await client.delete(`/product-lines/${code}`);
}
