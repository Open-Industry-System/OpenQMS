import { expect } from "@playwright/test";
import { getSeedState } from "../fixtures/seed-state";
import { dfmeaSession as seededSession } from "./dfmea-session";

export async function prepareSupplierAdmission(supplier: {
  supplier_id: string; supplier_no: string; name: string; factory_id: string; manufacturing_site: string;
}, lineCode: string) {
  const admin = await seededSession("admin");
  const seed = await getSeedState();
  const factory = seed.factories.find(entry => entry.id === supplier.factory_id);
  if (!factory) throw new Error("缺少供应商测试接收工厂");
  const scope = { params: { factory_id: supplier.factory_id } };
  const from = new Date().toISOString().slice(0, 10);
  const through = new Date(Date.now() + 90 * 86400000).toISOString().slice(0, 10);
  const approvalScope = {
    manufacturing_site: supplier.manufacturing_site, receiving_factory_id: supplier.factory_id,
    product_line_code: lineCode, part_no: "OR-PV42", part_revision: "B", customer_name: "客户 A",
    effective_from: from, effective_to: through,
  };
  const { data: program } = await admin.post("/audit-programs", {
    program_year: Number(from.slice(0, 4)), audit_type: "process", scope: supplier.name,
    criteria: "OR-PV42 B 供方审核", product_line_code: lineCode,
  }, scope);
  const { data: audit } = await admin.post("/audit-plans", {
    program_id: program.program_id, audit_scope: `${supplier.name} ${supplier.manufacturing_site} OR-PV42 B 版`,
    audit_criteria: "原料批次可追溯和出货能力", planned_date: from,
    audit_category: "supplier", product_line_code: lineCode,
  }, scope);
  expect(audit.audit_category).toBe("supplier");
  await admin.post(`/audit-plans/${audit.audit_id}/start`, {}, scope);
  await admin.post(`/audit-plans/${audit.audit_id}/complete`, {}, scope);

  const { data: ppap } = await admin.post("/ppap", {
    supplier_id: supplier.supplier_id, part_no: approvalScope.part_no, part_name: "PV42 密封圈",
    drawing_revision: approvalScope.part_revision, customer_name: approvalScope.customer_name,
    product_line_code: lineCode, submission_level: 1,
    submission_direction: "inbound", manufacturing_site: supplier.manufacturing_site,
    manufacturing_scope: { process: "OP20", tool: "T20" }, submission_reason: "本地点初次准入",
  }, scope);
  const ppapPath = `/ppap/${ppap.submission_id}`;
  const psw = ppap.elements.find((element: { element_no: number }) => element.element_no === 17);
  if (!psw) throw new Error("缺少一级 PPAP 零件提交保证书");
  const file = new FormData();
  file.append("file", new Blob([
    `# PSW 供方保证书\n${supplier.name}在${supplier.manufacturing_site}生产 OR-PV42 B 版密封圈，提交客户 A 审查。`,
  ], { type: "text/markdown" }), "OR-PV42-PSW.md");
  await admin.put(`${ppapPath}/elements/${psw.element_id}/evidence`, file, scope);
  await admin.put(`${ppapPath}/elements/${psw.element_id}`, {
    status: "approved", disposition: "submit", source_version: "V1", notes: "已核对地点、料号和版本",
  }, scope);
  await admin.post(ppapPath + "/transition", { action: "submit" }, scope);
  await admin.post(ppapPath + "/transition", { action: "approve" }, scope);
  const supplierPath = `/suppliers/${supplier.supplier_id}`;
  await admin.post(supplierPath + "/approve", {
    approval_scope: approvalScope,
    supplier_selection: {
      procurement_review: "已核对采购物料和合同要求", quality_review: "试件密封性符合要求",
      delivery_review: "已确认周发运计划", capacity_review: "现场审核核对设备节拍",
      supply_continuity_review: "完成原料替代与停线应对核对",
    },
  }, scope);
  await admin.put(supplierPath, { audit_plan_id: audit.audit_id }, scope);
  return {
    supplier, ppapNo: ppap.ppap_no, from, through, factoryName: factory.name,
    approve: async () => {
      const { data } = await admin.post(supplierPath + "/confirm-approved", {
        approval_scope: approvalScope, audit_plan_id: audit.audit_id, ppap_submission_id: ppap.submission_id,
      }, scope);
      return data.approval.approval_no;
    },
  };
}
