import { useEffect, useState } from "react";
import { App, Form, Input, Modal, Select } from "antd";
import { useTranslation } from "react-i18next";
import { listPPAPs } from "../../../api/ppap";
import { approveSupplier, confirmApproved, reinstateSupplier, suspendSupplier } from "../../../api/supplier";
import type { AuditPlan, PPAPSubmission, Supplier, SupplierCertification, SupplierSupplyScope } from "../../../types";

export type SupplierDecision = "screen" | "approve" | "suspend" | "restore";

const reviewFields = ["procurement_review", "quality_review", "delivery_review", "capacity_review", "supply_continuity_review"];
const scopeFields = ["part_no", "part_revision", "customer_name", "effective_from", "effective_to"] as const;

interface DecisionFields {
  scope: Pick<SupplierSupplyScope, (typeof scopeFields)[number]>;
  selection: Record<string, string>;
  audit_plan_id: string;
  ppap_submission_id: string;
  certificate_ids?: string[];
  reason: string;
  effective_at: string;
  in_transit_disposition: string;
  scar_id: string;
  monitoring_plan: string;
}

export default function SupplierDecisionModal({
  supplier, action, audits, certificates, scars, onClose, onSaved,
}: {
  supplier: Supplier;
  action: SupplierDecision;
  audits: AuditPlan[];
  certificates: SupplierCertification[];
  scars: Array<{ id: string; no: string; status: string }>;
  onClose: () => void;
  onSaved: (record: Supplier) => void;
}) {
  const { t } = useTranslation("supplier");
  const { t: tc } = useTranslation("common");
  const { message } = App.useApp();
  const [form] = Form.useForm<DecisionFields>();
  const [saving, setSaving] = useState(false);
  const [ppaps, setPPAPs] = useState<PPAPSubmission[]>([]);
  const [ppapLoading, setPpapLoading] = useState(action === "approve");
  const site = supplier.manufacturing_site || supplier.address;
  const selectedScope = Form.useWatch("scope", form);

  useEffect(() => {
    if (action !== "approve") return;
    let active = true;
    listPPAPs({ supplier_id: supplier.supplier_id, status: "approved", page_size: 100 })
      .then(result => { if (active) setPPAPs(result.items); })
      .catch(() => { if (active) message.error(t("admission.loadPpapFailed")); })
      .finally(() => { if (active) setPpapLoading(false); });
    return () => { active = false; };
  }, [action, message, supplier.supplier_id, t]);

  async function save(values: DecisionFields) {
    const { supplier_id: id, updated_at: decisionVersion } = supplier;
    setSaving(true);
    try {
      let record: Supplier;
      if (action === "suspend") {
        record = await suspendSupplier(id, values.reason, supplier.approval_scope ? {
          supply_scope: supplier.approval_scope,
          effective_at: new Date(values.effective_at).toISOString(),
          in_transit_disposition: values.in_transit_disposition,
        } : undefined, decisionVersion);
      } else if (action === "restore") {
        record = await reinstateSupplier(id, { scar_id: values.scar_id, monitoring_plan: values.monitoring_plan }, decisionVersion);
      } else {
        if (!site || !supplier.product_scope) {
          message.error(t("admission.missingIdentity"));
          return;
        }
        const approval_scope = {
          ...values.scope, manufacturing_site: site, product_line_code: supplier.product_scope,
          receiving_factory_id: supplier.factory_id,
        };
        if (action === "screen") {
          record = await approveSupplier(id, { approval_scope, supplier_selection: values.selection }, decisionVersion);
        } else {
          const required_certifications = certificates.filter(cert => values.certificate_ids?.includes(cert.cert_id))
            .map(cert => ({ cert_id: cert.cert_id, manufacturing_site: site, activity_scope: cert.activity_scope || undefined }));
          record = await confirmApproved(id, {
            approval_scope, audit_plan_id: values.audit_plan_id, ppap_submission_id: values.ppap_submission_id,
            required_certifications, supplier_selection: values.selection,
          }, decisionVersion);
        }
      }
      message.success(t("messages.saveSuccess"));
      onSaved(record);
    } catch (error: unknown) {
      const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
      message.error(typeof detail === "string" ? detail : t("messages.operationFailed"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <Modal open title={t(`admission.actions.${action}`)} onCancel={onClose} onOk={() => form.submit()}
      okText={tc("actions.confirm")} cancelText={tc("actions.cancel")} confirmLoading={saving}>
      <Form form={form} layout="vertical" onFinish={save} initialValues={{
        scope: supplier.proposed_scope || undefined, audit_plan_id: supplier.audit_plan_id || undefined,
      }}>
        {(action === "screen" || action === "approve") && <>
          {scopeFields.map(field => (
            <Form.Item key={field} name={["scope", field]} label={t(`admission.fields.${field}`)} rules={[{ required: true }]}>
              <Input type={field.startsWith("effective") ? "date" : "text"} />
            </Form.Item>
          ))}
          {(action === "screen" || !supplier.proposed_scope) && reviewFields.map(field => (
            <Form.Item key={field} name={["selection", field]} label={t(`admission.fields.${field}`)}
              rules={[{ required: true, whitespace: true }]}>
              <Input maxLength={500} />
            </Form.Item>
          ))}
          {action === "approve" && <>
            <Form.Item name="audit_plan_id" label={t("form.auditPlan")} rules={[{ required: true }]}>
              <Select options={audits.filter(audit => audit.audit_category === "supplier" && audit.status === "completed")
                .map(audit => ({ value: audit.audit_id, label: audit.plan_no }))} />
            </Form.Item>
            <Form.Item name="ppap_submission_id" label="PPAP" rules={[{ required: true }]}>
              <Select loading={ppapLoading} options={ppaps.filter(ppap =>
                ppap.manufacturing_site === site && ppap.product_line_code === supplier.product_scope
                && ppap.part_no === selectedScope?.part_no && ppap.drawing_revision === selectedScope.part_revision
                && ppap.customer_name === selectedScope.customer_name
              ).map(ppap => ({ value: ppap.submission_id, label: ppap.ppap_no }))} />
            </Form.Item>
            <Form.Item name="certificate_ids" label={t("admission.fields.certificates")}>
              <Select mode="multiple" options={certificates.filter(cert => cert.verification_status === "verified" && cert.manufacturing_site === site)
                .map(cert => ({ value: cert.cert_id, label: cert.cert_no }))} />
            </Form.Item>
          </>}
        </>}
        {action === "suspend" && <>
          <Form.Item name="reason" label={t("messages.suspendReason")} rules={[{ required: true, whitespace: true }]}>
            <Input.TextArea maxLength={500} />
          </Form.Item>
          {supplier.approval_scope && <>
            <Form.Item name="effective_at" label={t("admission.fields.effective_at")} rules={[{ required: true }]}>
              <Input type="datetime-local" />
            </Form.Item>
            <Form.Item name="in_transit_disposition" label={t("admission.fields.in_transit_disposition")} rules={[{ required: true, whitespace: true }]}>
              <Input.TextArea maxLength={500} />
            </Form.Item>
          </>}
        </>}
        {action === "restore" && <>
          <Form.Item name="scar_id" label={t("admission.fields.closed_scar")} rules={[{ required: true }]}>
            <Select options={scars.filter(scar => scar.status === "closed").map(scar => ({ value: scar.id, label: scar.no }))} />
          </Form.Item>
          <Form.Item name="monitoring_plan" label={t("admission.fields.monitoring_plan")} rules={[{ required: true, whitespace: true }]}>
            <Input.TextArea maxLength={500} />
          </Form.Item>
        </>}
      </Form>
    </Modal>
  );
}
