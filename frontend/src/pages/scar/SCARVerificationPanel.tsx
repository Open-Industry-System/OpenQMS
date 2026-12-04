import { useState } from "react";
import { Alert, Button, Checkbox, DatePicker, Descriptions, Form, Input, InputNumber, Modal, Select, Space } from "antd";
import dayjs, { type Dayjs } from "dayjs";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";
import { getInspection, listInspections } from "../../api/iqc";
import DataCard from "../../components/design/DataCard";
import type {
  IqcInspection, SCARTransitionRequest, SCARVerificationBatchInput, SCARVerificationCriteria, SupplierSCAR,
} from "../../types";
import { formalIssuedVersions } from "./issuedVersions";

type PlanValues = Omit<SCARVerificationCriteria, "start_on" | "end_on"> & { window: [Dayjs, Dayjs]; reason?: string };
type VerificationValues = { batches: SCARVerificationBatchInput[]; reason?: string };

interface Props {
  scar: SupplierSCAR;
  canApprove: boolean;
  pending: boolean;
  onTransition: (request: SCARTransitionRequest) => Promise<boolean>;
}

const firstArticleCategories = new Set(["first_article", "first article", "首件", "首件检验", "首件检查"]);

export default function SCARVerificationPanel({ scar, canApprove, pending, onTransition }: Props) {
  const { t } = useTranslation("scar");
  const [planForm] = Form.useForm<PlanValues>();
  const [batchForm] = Form.useForm<VerificationValues>();
  const [planOpen, setPlanOpen] = useState(false);
  const [batchOpen, setBatchOpen] = useState(false);
  const [candidateLoading, setCandidateLoading] = useState(false);
  const [candidateError, setCandidateError] = useState(false);
  const [candidates, setCandidates] = useState<IqcInspection[]>([]);
  const selectedBatches = Form.useWatch("batches", batchForm);
  const plan = scar.verification_plan;
  const previousPlans = scar.verification_plan_history ?? [];
  const results = scar.effectiveness_history ?? [];
  const replies = scar.reply_versions ?? [];
  const reply = replies[replies.length - 1];
  const canRecord = canApprove && scar.status === "responded" && Boolean(reply) && !scar.effectiveness;
  const effectReceipt = scar.milestones?.find(stage => stage.name === "effectiveness");
  const canReview = plan && (!formalIssuedVersions(scar).length || effectReceipt?.reply_version === reply?.version);

  async function openPlan() {
    let original: IqcInspection | undefined;
    if (!plan && scar.source_id) {
      try {
        original = await getInspection(scar.source_id);
      } catch {
        // The server still checks the original source and the entered part number on approval.
      }
    }
    planForm.resetFields();
    planForm.setFieldsValue(plan ? {
      ...plan, window: [dayjs(plan.start_on), dayjs(plan.end_on)], reason: undefined,
    } : {
      part_no: original?.part_no ?? undefined, manufacturing_site: reply?.manufacturing_site ?? undefined,
      max_out_of_spec_per_lot: 0, requires_first_article: false,
    });
    setPlanOpen(true);
  }

  async function approvePlan(values: PlanValues) {
    const { window, reason, ...criteria } = values;
    if (await onTransition({
      action: "approve_verification_plan", reply_version: reply?.version,
      expected_plan_version: plan?.version, reason,
      verification_plan: { ...criteria, start_on: window[0].format("YYYY-MM-DD"), end_on: window[1].format("YYYY-MM-DD") },
    })) setPlanOpen(false);
  }

  async function openBatches() {
    if (!plan) return;
    batchForm.resetFields();
    batchForm.setFieldsValue({ batches: Array.from({ length: plan.distinct_lot_count }, () => ({} as SCARVerificationBatchInput)) });
    setBatchOpen(true);
    setCandidateError(false);
    setCandidateLoading(true);
    try {
      const response = await listInspections({
        supplier_id: scar.supplier_id, product_line_code: scar.product_line_code,
        factory_id: scar.factory_id,
        status: "judged", date_from: plan.start_on, date_to: plan.end_on, page_size: 100,
      });
      setCandidates(response.items.filter(item => item.part_no === plan.part_no && item.lot_no !== plan.original_lot
        && !item.re_inspection && ["accepted", "rejected"].includes(item.inspection_result)));
    } catch {
      setCandidates([]);
      setCandidateError(true);
    } finally {
      setCandidateLoading(false);
    }
  }

  async function submitBatches(values: VerificationValues) {
    if (await onTransition({
      action: "verify", reply_version: reply?.version, verification_plan_version: plan?.version,
      verification_batches: values.batches, reason: values.reason,
    })) setBatchOpen(false);
  }

  if (scar.status !== "responded" && !previousPlans.length && !results.length) return null;

  return (
    <DataCard title={t("verification.title")}>
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        {!plan && <Alert type="info" showIcon message={t(scar.source_type === "iqc" ? "verification.noPlan" : "verification.requiresIqc")} />}
        {previousPlans.map(entry => (
          <Descriptions key={entry.version} size="small" column={2} bordered title={t("verification.planVersion", { version: entry.version, reply: entry.reply_version })}>
            <Descriptions.Item label={t("verification.window")}>{entry.start_on} – {entry.end_on}</Descriptions.Item>
            <Descriptions.Item label={t("verification.source")}>{t("verification.iqc")} · {entry.original_lot}</Descriptions.Item>
            <Descriptions.Item label={t("reply.site")}>{entry.manufacturing_site}</Descriptions.Item>
            <Descriptions.Item label={t("verification.material")}>{entry.part_no} · {entry.part_revision}</Descriptions.Item>
            <Descriptions.Item label={t("verification.lotCount")}>{entry.distinct_lot_count}</Descriptions.Item>
            <Descriptions.Item label={t("verification.samplesPerLot")}>{entry.samples_per_lot}</Descriptions.Item>
            <Descriptions.Item label={t("verification.maxDefects")}>{entry.max_out_of_spec_per_lot}</Descriptions.Item>
            <Descriptions.Item label={t("verification.firstArticleRequired")}>
              {t(entry.requires_first_article ? "verification.required" : "verification.optional")}
            </Descriptions.Item>
            <Descriptions.Item label={t("verification.approvedAt")}>{new Date(entry.approved_at).toLocaleString()}</Descriptions.Item>
            {entry.reason && <Descriptions.Item label={t("verification.changeReason")}>{entry.reason}</Descriptions.Item>}
          </Descriptions>
        ))}
        {results.map(entry => (
          <Space key={entry.reply_version} direction="vertical" style={{ width: "100%" }}>
            <Alert showIcon type={scar.effectiveness?.reply_version !== entry.reply_version
              ? "info" : entry.result === "passed" ? "success" : "error"}
              message={t(scar.effectiveness?.reply_version !== entry.reply_version
                ? `verification.historical_${entry.result}` : `verification.${entry.result}`,
                { plan: entry.plan_version, reply: entry.reply_version })}
              description={entry.reason} />
            {entry.batches.map(batch => (
              <Descriptions key={batch.inspection_id} size="small" column={2} bordered>
                <Descriptions.Item label={t("verification.inspection")}>
                  <Link to={`/iqc/inspections/${batch.inspection_id}`}>{batch.inspection_no}</Link> · {batch.lot_no}
                </Descriptions.Item>
                <Descriptions.Item label={t("verification.recordedCount")}>{batch.sample_quantity} / {batch.out_of_spec_quantity}</Descriptions.Item>
                <Descriptions.Item label={t("verification.scopeConfirmation")}>{batch.manufacturing_site} · {batch.part_revision}</Descriptions.Item>
                <Descriptions.Item label={t("verification.traceability")}>{batch.traceability_reference}</Descriptions.Item>
                {batch.first_article && <Descriptions.Item label={t("verification.firstArticle")}>
                  {batch.first_article.item_name} · {t(batch.first_article.passed ? "verification.accepted" : "verification.rejected")}
                </Descriptions.Item>}
              </Descriptions>
            ))}
          </Space>
        ))}
        {canRecord && scar.source_type === "iqc" && (
          <Space wrap>
            <Button onClick={openPlan}>{t(plan ? "verification.revisePlan" : "verification.approvePlan")}</Button>
            {canReview && <Button type="primary" onClick={openBatches}>{t("verification.reviewBatches")}</Button>}
          </Space>
        )}
      </Space>

      <Modal forceRender title={t(plan ? "verification.revisePlan" : "verification.approvePlan")} open={planOpen} onCancel={() => setPlanOpen(false)} onOk={() => planForm.submit()} confirmLoading={pending}>
        <Form form={planForm} name="scar-verification-plan" layout="vertical" onFinish={approvePlan}>
          <Form.Item name="window" label={t("verification.window")} rules={[{ required: true }]}><DatePicker.RangePicker /></Form.Item>
          <Form.Item name="manufacturing_site" label={t("reply.site")} rules={[{ required: true, whitespace: true }]}><Input /></Form.Item>
          <Form.Item name="part_no" label={t("verification.partNo")} rules={[{ required: true, whitespace: true }]}><Input /></Form.Item>
          <Form.Item name="part_revision" label={t("verification.partRevision")} rules={[{ required: true, whitespace: true }]}><Input /></Form.Item>
          <Form.Item name="distinct_lot_count" label={t("verification.lotCount")} rules={[{ required: true }]}><InputNumber min={1} max={40} precision={0} /></Form.Item>
          <Form.Item name="samples_per_lot" label={t("verification.samplesPerLot")} rules={[{ required: true }]}><InputNumber min={1} precision={0} /></Form.Item>
          <Form.Item name="max_out_of_spec_per_lot" label={t("verification.maxDefects")} rules={[{ required: true }]}><InputNumber min={0} precision={0} /></Form.Item>
          <Form.Item name="requires_first_article" valuePropName="checked"><Checkbox>{t("verification.firstArticleRequired")}</Checkbox></Form.Item>
          {plan && <Form.Item name="reason" label={t("verification.changeReason")} rules={[{ required: true, whitespace: true }]}><Input.TextArea maxLength={2000} /></Form.Item>}
        </Form>
      </Modal>

      <Modal forceRender title={t("verification.reviewBatches")} open={batchOpen} onCancel={() => setBatchOpen(false)} onOk={() => batchForm.submit()} confirmLoading={pending}>
        {candidateError && <Alert type="error" showIcon message={t("verification.iqcUnavailable")} />}
        {!candidateError && !candidateLoading && candidates.length === 0 && <Alert type="info" showIcon message={t("verification.noCandidates")} />}
        <Form form={batchForm} name="scar-verification-batches" layout="vertical" onFinish={submitBatches}>
          <Form.List name="batches">
            {fields => fields.map(field => {
              const inspection = candidates.find(item => item.inspection_id === selectedBatches?.[field.name]?.inspection_id);
              const firstArticles = inspection?.items?.filter(item => firstArticleCategories.has(item.category.trim().toLowerCase())) ?? [];
              return (
                <section key={field.key}>
                  <Form.Item name={[field.name, "inspection_id"]} label={t("verification.batch", { number: field.name + 1 })} rules={[{ required: true }]}>
                    <Select showSearch optionFilterProp="label" loading={candidateLoading} virtual={false} options={candidates.map(item => ({
                      value: item.inspection_id, label: `${item.inspection_no} · ${item.lot_no} · ${item.inspection_date}`,
                    }))} onChange={() => batchForm.setFieldValue(["batches", field.name, "first_article_item_id"], undefined)} />
                  </Form.Item>
                  <Form.Item name={[field.name, "manufacturing_site"]} label={t("reply.site")} rules={[{ required: true, whitespace: true }]}><Input /></Form.Item>
                  <Form.Item name={[field.name, "part_revision"]} label={t("verification.partRevision")} rules={[{ required: true, whitespace: true }]}><Input /></Form.Item>
                  <Form.Item name={[field.name, "traceability_reference"]} label={t("verification.traceability")} rules={[{ required: true, whitespace: true }]}><Input /></Form.Item>
                  {plan?.requires_first_article && <Form.Item name={[field.name, "first_article_item_id"]} label={t("verification.firstArticle")} rules={[{ required: true }]}>
                    <Select virtual={false} options={firstArticles.map(item => ({ value: item.item_id, label: item.item_name }))} />
                  </Form.Item>}
                </section>
              );
            })}
          </Form.List>
          <Form.Item name="reason" label={t("verification.reviewNotes")}><Input.TextArea maxLength={2000} /></Form.Item>
        </Form>
      </Modal>
    </DataCard>
  );
}
