import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Alert, Button, Descriptions, Form, Modal, Select, Space, Typography } from "antd";
import { useTranslation } from "react-i18next";
import { listGauges } from "../../api/msa";
import { listInspectionCharacteristics } from "../../api/spc";
import type { ControlPlanMeasurementLinks, CPVersionItem } from "../../types";
import type { Gauge } from "../../types/msa";
import type { InspectionCharacteristic } from "../../types/spc";

interface Props {
  item: CPVersionItem;
  productLineCode?: string;
  factoryId?: string;
  editable: boolean;
  onClose: () => void;
  onApply: (links: ControlPlanMeasurementLinks) => void;
}

interface MeasurementOption {
  value: string;
  label: string;
}

async function loadAllOptions<T>(loadPage: (page: number) => Promise<{ items: T[]; total: number }>) {
  const records: T[] = [];
  let page = 1;
  while (true) {
    const { items, total } = await loadPage(page);
    records.push(...items);
    if (records.length >= total || items.length === 0) return records;
    page += 1;
  }
}

function includeLinkedOption(options: MeasurementOption[], id: string | null) {
  return id && !options.some((option) => option.value === id)
    ? [{ value: id, label: id }, ...options]
    : options;
}

function loadErrorKey(error: PromiseRejectedResult) {
  const status = (error.reason as { response?: { status?: number } } | null)?.response?.status;
  return status === 403 ? "measurement.permissionDenied" : "measurement.loadFailed";
}

export default function MeasurementLinksModal({ item, productLineCode, factoryId, editable, onClose, onApply }: Props) {
  const { t } = useTranslation("controlPlan");
  const { t: tc } = useTranslation("common");
  const [gaugeId, setGaugeId] = useState(item.gauge_id ?? null);
  const [chartId, setChartId] = useState(item.spc_chart_id ?? null);
  const [gaugeOptions, setGaugeOptions] = useState<PromiseSettledResult<Gauge[]>>();
  const [chartOptions, setChartOptions] = useState<PromiseSettledResult<InspectionCharacteristic[]>>();

  useEffect(() => {
    if (!editable) return;
    let ignore = false;
    const scope = { product_line: productLineCode || undefined, factory_id: factoryId };
    Promise.allSettled([
      loadAllOptions((page) => listGauges({ ...scope, page, page_size: 100, status: "active" })),
      loadAllOptions((page) => listInspectionCharacteristics({ ...scope, page, page_size: 100 })),
    ]).then(([gauges, charts]) => {
      if (ignore) return;
      setGaugeOptions(gauges);
      setChartOptions(charts);
    });
    return () => { ignore = true; };
  }, [editable, factoryId, productLineCode]);

  const gauges = gaugeOptions?.status === "fulfilled" ? gaugeOptions.value : [];
  const charts = chartOptions?.status === "fulfilled" ? chartOptions.value : [];
  const gauge = gauges.find((record) => record.gauge_id === gaugeId);
  const chart = charts.find((record) => record.ic_id === chartId);
  const changed = gaugeId !== (item.gauge_id ?? null) || chartId !== (item.spc_chart_id ?? null);
  const characteristic = [item.characteristic_no, item.product_characteristic, item.process_characteristic].filter(Boolean).join(" · ");

  return (
    <Modal
      open
      title={t("measurement.title")}
      onCancel={onClose}
      okText={t("measurement.apply")}
      cancelText={tc("actions.cancel")}
      okButtonProps={{ disabled: !changed }}
      onOk={() => onApply({ gauge_id: gaugeId, spc_chart_id: chartId })}
      footer={editable ? undefined : <Button onClick={onClose}>{tc("actions.close")}</Button>}
    >
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        <Descriptions column={1} size="small">
          {characteristic && <Descriptions.Item label={t("column.characteristic")}>{characteristic}</Descriptions.Item>}
          {item.specification_tolerance && (
            <Descriptions.Item label={t("column.specificationTolerance")}>{item.specification_tolerance}</Descriptions.Item>
          )}
        </Descriptions>
        {editable && (
          <Form layout="vertical">
            <Form.Item label={t("measurement.gauge")} htmlFor="cp-measurement-gauge">
              <Select
                id="cp-measurement-gauge"
                value={gaugeId}
                allowClear
                showSearch
                optionFilterProp="label"
                loading={!gaugeOptions}
                disabled={gaugeOptions?.status !== "fulfilled"}
                placeholder={t("measurement.selectGauge")}
                onChange={(value) => setGaugeId(value ?? null)}
                options={includeLinkedOption(gauges.map((record) => ({
                  value: record.gauge_id,
                  label: `${record.gauge_no} · ${record.name}`,
                })), gaugeId)}
              />
              {gaugeOptions?.status === "rejected" && (
                <Typography.Text type="danger" role="alert">{t(loadErrorKey(gaugeOptions))}</Typography.Text>
              )}
            </Form.Item>
            <Form.Item label={t("measurement.spc")} htmlFor="cp-measurement-chart" style={{ marginBottom: 0 }}>
              <Select
                id="cp-measurement-chart"
                value={chartId}
                allowClear
                showSearch
                optionFilterProp="label"
                loading={!chartOptions}
                disabled={chartOptions?.status !== "fulfilled"}
                placeholder={t("measurement.selectSpc")}
                onChange={(value) => setChartId(value ?? null)}
                options={includeLinkedOption(charts.map((record) => ({
                  value: record.ic_id,
                  label: `${record.ic_code} · ${record.characteristic_name} · ${record.process_name}`,
                })), chartId)}
              />
              {chartOptions?.status === "rejected" && (
                <Typography.Text type="danger" role="alert">{t(loadErrorKey(chartOptions))}</Typography.Text>
              )}
            </Form.Item>
          </Form>
        )}
        <Descriptions column={1} size="small">
          {gaugeId && (
            <Descriptions.Item label={t("measurement.gauge")}>
              <Link to={`/msa/gauges/${gaugeId}`} target="_blank" rel="noreferrer">
                {gauge?.gauge_no ?? gaugeId}
              </Link>
            </Descriptions.Item>
          )}
          {chartId && (
            <Descriptions.Item label={t("measurement.spc")}>
              <Link to={`/spc/${chartId}`} target="_blank" rel="noreferrer">
                {chart?.ic_code ?? chartId}
              </Link>
            </Descriptions.Item>
          )}
          {chart && (
            <Descriptions.Item label={t("measurement.spcSpecifications")}>
              {chart.spec_lower} – {chart.spec_upper}
            </Descriptions.Item>
          )}
          {item.msa_study_id && (
            <Descriptions.Item label={t("measurement.msaStudy")}>
              <Link to={`/msa/studies/grr/${item.msa_study_id}`} target="_blank" rel="noreferrer">
                {item.msa_study_id}
              </Link>
            </Descriptions.Item>
          )}
          {item.msa_result_id && (
            <Descriptions.Item label={t("measurement.msaResult")}>{item.msa_result_id}</Descriptions.Item>
          )}
        </Descriptions>
        {editable && gaugeId && <Alert type="info" showIcon message={t("measurement.msaValidation")} />}
      </Space>
    </Modal>
  );
}
