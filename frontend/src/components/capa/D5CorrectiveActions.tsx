import { useEffect, useState } from "react";
import { Alert, Button, Card, Form, Input, List, Select, Space } from "antd";
import { listCapaParticipants, listVerifications } from "../../api/capa";
import {
  listCorrectiveActions, recordCorrectiveAction, type CorrectiveActionInput, type CorrectiveActionRecord,
} from "../../api/capaStageEvidence";
import type { Verification } from "../../types";
import { isAxiosError } from "axios";

interface Props {
  capaId: string;
  canEdit: boolean;
}

const requiredText = [{ required: true, whitespace: true, message: "请填写此项" }];

export default function D5CorrectiveActions(props: Props) {
  return <D5Panel key={props.capaId} {...props} />;
}

function D5Panel({ capaId, canEdit }: Props) {
  const [items, setItems] = useState<CorrectiveActionRecord[]>();
  const [owners, setOwners] = useState<Awaited<ReturnType<typeof listCapaParticipants>>>([]);
  const [causes, setCauses] = useState<Verification[]>([]);
  const [loadError, setLoadError] = useState<string>();
  const [choiceError, setChoiceError] = useState(false);
  const [saveError, setSaveError] = useState<string>();
  const [saving, setSaving] = useState(false);
  const [form] = Form.useForm<CorrectiveActionInput>();

  useEffect(() => {
    let active = true;
    listCorrectiveActions(capaId).then((rows) => {
      if (active) setItems(rows);
    }).catch(() => {
      if (active) setLoadError("永久纠正措施暂时无法读取");
    });
    return () => { active = false; };
  }, [capaId]);

  useEffect(() => {
    if (!canEdit) return;
    let active = true;
    listCapaParticipants(capaId).then((people) => {
      if (active) setOwners(people);
    }).catch(() => { if (active) setChoiceError(true); });
    listVerifications(capaId).then((entries) => {
      if (active) setCauses(entries.filter((entry) => entry.conclusion === "passed" && entry.verified_by));
    }).catch(() => { if (active) setChoiceError(true); });
    return () => { active = false; };
  }, [capaId, canEdit]);

  const save = async (values: CorrectiveActionInput) => {
    setSaving(true);
    setSaveError(undefined);
    try {
      const record = await recordCorrectiveAction(capaId, values);
      setItems((rows) => [...(rows ?? []), record]);
      form.resetFields();
    } catch (error) {
      const detail = isAxiosError(error) ? error.response?.data?.detail : undefined;
      setSaveError(typeof detail === "string" ? detail : "永久纠正措施保存失败，请核对填写内容并重试。");
    } finally {
      setSaving(false);
    }
  };

  const ownerOptions = owners.map((owner) => ({ value: owner.user_id, label: owner.display_name || owner.username }));
  const causeOptions = causes.map((cause) => ({ value: cause.verification_id, label: cause.root_cause_text }));

  return (
    <Card title="永久纠正措施记录" size="small" data-e2e="d5-corrective-actions" style={{ marginTop: 16 }}>
      {loadError && <Alert type="error" message={loadError} />}
      <List loading={!items && !loadError} dataSource={items || []} locale={{ emptyText: "尚未登记永久纠正措施" }}
        rowKey={(item) => item.action_id} renderItem={(item) => (
          <List.Item>
            <Space direction="vertical" size={2}>
              <strong>{item.description}</strong>
              <span>已确认根因　{item.cause}</span>
              <span>责任人　{ownerOptions.find((owner) => owner.value === item.owner_id)?.label ?? item.owner_id}</span>
              <span>计划完成日期　{item.planned_date}</span>
              <span>实施工序或范围　{item.process_step}</span>
              <span>验证方法　{item.verification_method}</span>
            </Space>
          </List.Item>
        )} />
      {canEdit && <Form form={form} layout="vertical" onFinish={save} style={{ marginTop: 16 }}>
        {choiceError && <Alert type="error" message="无法读取已确认根因或可选责任人，请刷新后重试。" />}
        {saveError && <Alert type="error" message={saveError} />}
        <Form.Item name="verification_id" label="已确认根因" rules={[{ required: true, message: "请选择已确认的根因" }]}>
          <Select showSearch optionFilterProp="label" options={causeOptions} placeholder="选择 D4 已验证通过的根因" />
        </Form.Item>
        <Form.Item name="description" label="纠正措施" rules={requiredText}><Input.TextArea rows={2} maxLength={2000} /></Form.Item>
        <Form.Item name="owner_id" label="责任人" rules={[{ required: true, message: "请选择责任人" }]}>
          <Select showSearch optionFilterProp="label" options={ownerOptions} placeholder="选择当前厂线的责任人" />
        </Form.Item>
        <Form.Item name="planned_date" label="计划完成日期" rules={requiredText}><Input type="date" /></Form.Item>
        <Form.Item name="process_step" label="实施工序或范围" rules={requiredText}><Input maxLength={2000} /></Form.Item>
        <Form.Item name="verification_method" label="验证方法" rules={requiredText}><Input.TextArea rows={2} maxLength={2000} /></Form.Item>
        <Button type="primary" htmlType="submit" loading={saving} disabled={!items || !owners.length || !causes.length}>
          登记永久纠正措施
        </Button>
      </Form>}
    </Card>
  );
}
