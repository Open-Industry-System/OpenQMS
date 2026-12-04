import { useEffect, useState } from "react";
import { Alert, Button, Card, Col, Form, Input, InputNumber, List, Row, Space, Tag } from "antd";
import { isAxiosError } from "axios";
import {
  listEffectivenessVerifications, recordEffectivenessVerification,
  type EffectivenessCriteria, type EffectivenessLot, type EffectivenessVerificationRecord,
} from "../../api/capaStageEvidence";

interface Props {
  capaId: string;
  canEdit: boolean;
  partNo?: string | null;
  partRevision?: string | null;
}

interface FormValues {
  implemented_at: string;
  implementation_references: string;
  criteria: EffectivenessCriteria;
  lots: EffectivenessLot[];
}

const requiredText = [{ required: true, whitespace: true, message: "请填写此项" }];
const requiredNumber = [{ required: true, type: "number" as const, message: "请填写数值" }];
const scopeFields = [
  ["part_no", "零件号"], ["spec_revision", "图纸版本"], ["process_step", "工序"],
] as const;
const countFields = [
  ["minimum_lots", "最少验证批数", 1],
  ["minimum_sample_per_lot", "每批最小样本数", 1],
  ["max_nonconforming_per_lot", "每批允许不合格数", 0],
] as const;

function references(text: string) {
  return text.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
}

export default function D6EffectivenessVerifications(props: Props) {
  return <D6Panel key={props.capaId} {...props} />;
}

function D6Panel({ capaId, canEdit, partNo, partRevision }: Props) {
  const [items, setItems] = useState<EffectivenessVerificationRecord[]>();
  const [loadError, setLoadError] = useState(false);
  const [saveError, setSaveError] = useState<string>();
  const [saving, setSaving] = useState(false);
  const [form] = Form.useForm<FormValues>();
  const initialScope = { part_no: partNo || undefined, spec_revision: partRevision || undefined };

  useEffect(() => {
    let active = true;
    listEffectivenessVerifications(capaId).then((rows) => {
      if (active) setItems(rows);
    }).catch(() => { if (active) setLoadError(true); });
    return () => { active = false; };
  }, [capaId]);

  const save = async (values: FormValues) => {
    setSaving(true);
    setSaveError(undefined);
    try {
      const record = await recordEffectivenessVerification(capaId, {
        implemented_at: new Date(values.implemented_at).toISOString(),
        implementation_references: references(values.implementation_references),
        criteria: values.criteria,
        lots: values.lots.map((lot) => ({ ...lot, measured_at: new Date(lot.measured_at).toISOString() })),
      });
      setItems((rows) => [...(rows ?? []), record]);
      form.resetFields();
    } catch (error) {
      const detail = isAxiosError(error) ? error.response?.data?.detail : undefined;
      setSaveError(typeof detail === "string" ? detail : "效果验证保存失败，请核对填写内容并重试。");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Card title="效果验证记录" size="small" data-e2e="d6-effectiveness-verifications" style={{ marginTop: 16 }}>
      {loadError && <Alert type="error" message="效果验证记录暂时无法读取" />}
      <List loading={!items && !loadError} dataSource={[...(items ?? [])].reverse()} locale={{ emptyText: "尚未登记效果验证" }}
        rowKey={(record) => record.verification_id} renderItem={(record) => (
          <List.Item>
            <Space direction="vertical" size={4}>
              <span><Tag color={record.result === "passed" ? "success" : "error"}>
                {record.result === "passed" ? "验证通过" : "验证未通过"}
              </Tag>{new Date(record.recorded_at).toLocaleString()}</span>
              {record.issues.map((issue, index) => <div key={`${issue}-${index}`}>{issue}</div>)}
              <span>实施时间　{new Date(record.implemented_at).toLocaleString()}</span>
              <details>
                <summary>查看实施出处、准则和批次实测</summary>
                <div>实施出处　{record.implementation_references.join("、")}</div>
                <div>零件、图纸与工序　{record.criteria.part_no}／{record.criteria.spec_revision}／{record.criteria.process_step}</div>
                <div>判定准则　至少 {record.criteria.minimum_lots} 批，每批至少 {record.criteria.minimum_sample_per_lot} 件，
                  允许不合格 {record.criteria.max_nonconforming_per_lot} 件，首件直径 {record.criteria.diameter_lower_mm}～{record.criteria.diameter_upper_mm} mm</div>
                <ul>
                  {record.lots.map((lot, index) => (
                    <li key={`${lot.lot_no}-${index}`}>
                      {lot.lot_no} · {lot.part_no}／{lot.spec_revision}／{lot.process_step} · {new Date(lot.measured_at).toLocaleString()} ·
                      样本 {lot.sample_qty} 件，不合格 {lot.nonconforming_qty} 件，首件直径 {lot.first_article_diameter_mm ?? "未记录"} mm · {lot.reference}
                    </li>
                  ))}
                </ul>
              </details>
            </Space>
          </List.Item>
        )} />
      {canEdit && <Form form={form} layout="vertical" onFinish={save} style={{ marginTop: 16 }}
        initialValues={{ criteria: initialScope, lots: [initialScope] }}>
        {saveError && <Alert type="error" message={saveError} />}
        <Form.Item name="implemented_at" label="实际实施时间（本地时间）" rules={requiredText}>
          <Input type="datetime-local" step={1} />
        </Form.Item>
        <Form.Item name="implementation_references" label="实施证据出处" extra="每行填写一条可追溯的单号或出处。"
          rules={[...requiredText, { validator: async (_, value: string | undefined) => {
            const entries = references(value ?? "");
            if (entries.length > 100 || entries.some((entry) => entry.length > 2000)) {
              throw new Error("最多填写 100 条出处，每条不超过 2000 字。");
            }
          } }]}>
          <Input.TextArea rows={2} />
        </Form.Item>
        <fieldset style={{ border: 0, padding: 0 }}>
          <legend>验证准则</legend>
          <Row gutter={12}>
            {scopeFields.map(([name, label]) => (
              <Col xs={24} md={8} key={name}><Form.Item name={["criteria", name]} label={label} rules={requiredText}>
                <Input maxLength={2000} />
              </Form.Item></Col>
            ))}
            {countFields.map(([name, label, min]) => (
              <Col xs={24} md={8} key={name}><Form.Item name={["criteria", name]} label={label}
                rules={[{ required: true, type: "integer", min, message: `请输入不小于 ${min} 的整数` }]}>
                <InputNumber min={min} style={{ width: "100%" }} />
              </Form.Item></Col>
            ))}
            <Col xs={24} md={12}><Form.Item name={["criteria", "diameter_lower_mm"]} label="直径下限（mm）" rules={requiredNumber}>
              <InputNumber style={{ width: "100%" }} />
            </Form.Item></Col>
            <Col xs={24} md={12}><Form.Item name={["criteria", "diameter_upper_mm"]} label="直径上限（mm）" rules={requiredNumber}>
              <InputNumber style={{ width: "100%" }} />
            </Form.Item></Col>
          </Row>
        </fieldset>
        <Form.List name="lots">
          {(fields, { add, remove }) => (
            <Space direction="vertical" style={{ display: "flex", marginBottom: 16 }}>
              {fields.map(({ key, name }) => (
                <Card key={key} size="small" title={`实测批次 ${name + 1}`} extra={fields.length > 1 &&
                  <Button type="text" danger onClick={() => remove(name)} aria-label={`移除实测批次 ${name + 1}`}>移除</Button>}>
                  <Row gutter={12}>
                    <Col xs={24} md={12}><Form.Item name={[name, "lot_no"]} label="实测批号" rules={requiredText}>
                      <Input maxLength={2000} />
                    </Form.Item></Col>
                    <Col xs={24} md={12}><Form.Item name={[name, "measured_at"]} label="量测时间（本地时间）" rules={requiredText}>
                      <Input type="datetime-local" step={1} />
                    </Form.Item></Col>
                    {scopeFields.map(([field, label]) => (
                      <Col xs={24} md={8} key={field}><Form.Item name={[name, field]} label={`实测${label}`} rules={requiredText}>
                        <Input maxLength={2000} />
                      </Form.Item></Col>
                    ))}
                    {([["sample_qty", "实际样本数"], ["nonconforming_qty", "实际不合格数"]] as const).map(([field, label]) => (
                      <Col xs={24} md={8} key={field}><Form.Item name={[name, field]} label={label}
                        rules={[{ required: true, type: "integer", min: 0, message: "请输入非负整数" }]}>
                        <InputNumber min={0} style={{ width: "100%" }} />
                      </Form.Item></Col>
                    ))}
                    <Col xs={24} md={8}><Form.Item name={[name, "first_article_diameter_mm"]} label="首件实测直径（mm）" rules={requiredNumber}>
                      <InputNumber style={{ width: "100%" }} />
                    </Form.Item></Col>
                    <Col span={24}><Form.Item name={[name, "reference"]} label="原始量测出处" rules={requiredText}>
                      <Input maxLength={2000} />
                    </Form.Item></Col>
                  </Row>
                </Card>
              ))}
              <Button disabled={fields.length >= 500} onClick={() => {
                const criteria = form.getFieldValue("criteria");
                add({ part_no: criteria?.part_no, spec_revision: criteria?.spec_revision, process_step: criteria?.process_step });
              }}>添加实测批次</Button>
            </Space>
          )}
        </Form.List>
        <Button type="primary" htmlType="submit" loading={saving} disabled={!items}>登记效果验证</Button>
      </Form>}
    </Card>
  );
}
