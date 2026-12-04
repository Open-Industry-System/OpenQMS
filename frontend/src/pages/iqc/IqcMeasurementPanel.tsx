import { useEffect, useState } from "react";
import { App, Button, Checkbox, Form, Input, InputNumber, Select, Table } from "antd";
import { useTranslation } from "react-i18next";
import { listMeasurementGauges, updateInspectionItems } from "../../api/iqc";
import { DataCard } from "../../components/design";
import type { IqcInspectionDetail, IqcInspectionItem, IqcItemMeasurement } from "../../types";

interface MeasurementForm {
  item_id: string;
  sample_id: string;
  position?: string;
  measured_value?: number;
  unit?: string;
  gauge_id?: string;
  attribute_result?: string;
  defects?: string[];
  requires_msa?: boolean;
  msa_certificate_id?: string;
}

export default function IqcMeasurementPanel({ inspection, reload }: {
  inspection: IqcInspectionDetail;
  reload: () => Promise<void>;
}) {
  const { t } = useTranslation("iqc");
  const { message } = App.useApp();
  const [form] = Form.useForm<MeasurementForm>();
  const [gauges, setGauges] = useState<Awaited<ReturnType<typeof listMeasurementGauges>>>([]);
  const [search, setSearch] = useState("");
  const [loadingGauges, setLoadingGauges] = useState(false);
  const [gaugeError, setGaugeError] = useState(false);
  const [saving, setSaving] = useState(false);
  const itemId = Form.useWatch("item_id", form);
  const needsMsa = Form.useWatch("requires_msa", form);
  const item = inspection.items.find(entry => entry.item_id === itemId);
  const measuring = item?.inspect_type === "variable";

  useEffect(() => {
    if (!measuring) return;
    let active = true;
    setLoadingGauges(true);
    setGaugeError(false);
    const request = setTimeout(() => {
      listMeasurementGauges(inspection.inspection_id, search.trim() || undefined)
        .then(result => { if (active) setGauges(result); })
        .catch(() => { if (active) setGaugeError(true); })
        .finally(() => { if (active) setLoadingGauges(false); });
    }, 180);
    return () => { active = false; clearTimeout(request); };
  }, [inspection.inspection_id, measuring, search]);

  const save = async (values: MeasurementForm) => {
    if (!item || saving) return;
    const sequence = Math.max(0, ...item.measurements.map(row => row.sequence_no)) + 1;
    const source = { sequence_no: sequence, sample_id: values.sample_id, position: values.position || undefined };
    const evidence = measuring ? {
      measured_value: values.measured_value, unit: values.unit || item.spec_unit,
      gauge_id: values.gauge_id, requires_msa: values.requires_msa,
      msa_certificate_id: values.requires_msa ? values.msa_certificate_id : undefined,
    } : {
      attribute_result: values.attribute_result,
      defects: values.defects?.map(code => ({ code })) ?? [],
    };
    setSaving(true);
    try {
      await updateInspectionItems(inspection.inspection_id, [{
        item_id: item.item_id, append_measurements: true, measurements: [{ ...source, ...evidence }],
      }]);
      form.resetFields(["sample_id", "position", "measured_value", "attribute_result", "defects"]);
      message.success(t("messages.itemsUpdated"));
      await reload();
    } catch (failure) {
      const detail: unknown = (failure as { response?: { data?: { detail?: unknown } } }).response?.data?.detail;
      message.error(typeof detail === "string" ? detail : t("measurement.saveFailed"));
    } finally {
      setSaving(false);
    }
  };

  return <DataCard title={t("detail.enterResults")}>
    <Form form={form} onFinish={save} layout="vertical">
      <Form.Item name="item_id" label={t("table.itemName")} rules={[{ required: true }]}>
        <Select virtual={false} options={inspection.items.map(entry => ({ value: entry.item_id, label: entry.item_name }))}
          onChange={() => form.resetFields(["unit", "gauge_id", "requires_msa", "msa_certificate_id"])} />
      </Form.Item>
      {item && <>
        <Form.Item name="sample_id" label={t("measurement.sampleId")} rules={[{ required: true, whitespace: true }]}>
          <Input maxLength={150} />
        </Form.Item>
        <Form.Item name="position" label={t("measurement.position")}><Input maxLength={150} /></Form.Item>
        {measuring ? <>
          <Form.Item name="measured_value" label={t("measurement.rawValue")} rules={[{ required: true }]}>
            <InputNumber stringMode={false} />
          </Form.Item>
          <Form.Item name="unit" label={t("measurement.unit")}><Input maxLength={20} placeholder={item.spec_unit ?? undefined} /></Form.Item>
          <Form.Item name="gauge_id" label={t("measurement.gauge")} rules={[{ required: true }]}
            help={gaugeError ? t("measurement.gaugeLoadFailed") : undefined}>
            <Select virtual={false} showSearch filterOption={false} onSearch={setSearch} loading={loadingGauges}
              options={gauges.map(gauge => ({ value: gauge.gauge_id, label: `${gauge.gauge_no} ${gauge.name}` }))} />
          </Form.Item>
          <Form.Item name="requires_msa" valuePropName="checked"><Checkbox>{t("measurement.requiresMsa")}</Checkbox></Form.Item>
          {needsMsa && <Form.Item name="msa_certificate_id" label={t("measurement.msaReference")}
            rules={[{ required: true, whitespace: true }]} preserve={false}>
            <Input />
          </Form.Item>}
        </> : <>
          <Form.Item name="attribute_result" label={t("table.result")} rules={[{ required: true }]}>
            <Select options={[
              { value: "pass", label: t("status.result.accepted") }, { value: "fail", label: t("status.result.rejected") },
            ]} />
          </Form.Item>
          <Form.Item name="defects" label={t("measurement.defects")}><Select mode="tags" /></Form.Item>
        </>}
        <Button type="primary" htmlType="submit" loading={saving}>{t("form.submitResult")}</Button>
      </>}
    </Form>
  </DataCard>;
}

export function IqcRecordedSamples({ item }: { item: IqcInspectionItem }) {
  const { t } = useTranslation("iqc");
  return <Table<IqcItemMeasurement> size="small" rowKey="measurement_id" dataSource={item.measurements}
    pagination={{ pageSize: 10, hideOnSinglePage: true }} columns={[
      { title: t("measurement.sampleId"), render: (_, row) => row.sample_id || row.sequence_no },
      { title: t("measurement.position"), dataIndex: "position" },
      { title: t("measurement.rawValue"), render: (_, row) => row.measured_value == null ? "—" : `${row.measured_value} ${row.unit ?? ""}` },
      { title: t("measurement.convertedValue"), render: (_, row) => row.normalized_value == null ? "—" : `${row.normalized_value} ${row.normalized_unit ?? ""}` },
      { title: t("table.result"), render: (_, row) => row.attribute_result === "pass" ? t("status.result.accepted")
        : row.attribute_result === "fail" ? t("status.result.rejected") : "—" },
      { title: t("measurement.defects"), render: (_, row) => row.defects?.map(defect => defect.code).join("、") },
      { title: t("measurement.calibrationReference"), dataIndex: "calibration_reference" },
    ]} />;
}
