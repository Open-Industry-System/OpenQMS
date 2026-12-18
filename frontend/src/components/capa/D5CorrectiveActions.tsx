import { useEffect, useState, type ReactNode } from "react";
import { Alert, Button, Form, Input, Select, Space, Tag, Typography } from "antd";
import { PlusOutlined } from "@ant-design/icons";
import { isAxiosError } from "axios";
import { listCapaParticipants, listVerifications, type CapaParticipant } from "../../api/capa";
import {
  listCorrectiveActions, recordCorrectiveAction, type CorrectiveActionInput, type CorrectiveActionRecord,
} from "../../api/capaStageEvidence";
import type { D5Measure } from "../../api/d5Proposals";
import type { Verification } from "../../types";
import { useR6Resource } from "./useR6Resource";
import { useCapaChildRequests } from "./useCapaViewRequests";
import "./D5CorrectiveActions.css";

interface Props {
  capaId: string;
  canEdit: boolean;
  label?: ReactNode;
  assistant?: ReactNode;
  legacy?: ReactNode;
  measures?: D5Measure[];
  measuresLoading?: boolean;
  measureNotice?: string;
  history?: (measure: D5Measure) => ReactNode;
  requiresExecution?: boolean;
  onPendingChange?: (pending: boolean) => void;
  onChanged?: () => void;
}

type Editor = { kind: "manual" } | { kind: "adopted"; id: string; version: string };
const requiredText = [{ required: true, whitespace: true, message: "请填写此项" }];

export default function D5CorrectiveActions(props: Props) {
  return <D5Panel key={props.capaId} {...props} />;
}

function D5Panel({
  capaId, canEdit, label, assistant, legacy, measures = [], measuresLoading, measureNotice,
  history, requiresExecution, onChanged, onPendingChange,
}: Props) {
  const actions = useR6Resource(capaId, "actions", signal => listCorrectiveActions(capaId, signal));
  const [editor, setEditor] = useState<Editor | null>(null);
  const [owners, setOwners] = useState<CapaParticipant[]>();
  const verified = useR6Resource(capaId, canEdit ? "verified" : "readonly", async signal => {
    if (!canEdit) return [];
    const entries = await listVerifications(capaId, signal);
    return entries.filter(entry => entry.conclusion === "passed" && entry.verified_by)
      .map(({ verification_id, root_cause_text }) => ({ verification_id, root_cause_text }));
  });
  const causes = verified.data ?? [];
  const [choiceError, setChoiceError] = useState(false);
  const [expanded, setExpanded] = useState<string>();
  const [dirty, setDirty] = useState(false);
  const [notice, setNotice] = useState("");

  useEffect(() => {
    setOwners(undefined);
    setChoiceError(false);
    if (!canEdit) return;
    let active = true;
    listCapaParticipants(capaId)
      .then(people => { if (active) setOwners(people); })
      .catch(() => { if (active) setChoiceError(true); });
    return () => { active = false; };
  }, [capaId, canEdit]);

  const rows = actions.data ?? [];
  const manual = rows.filter(item => !item.measure_id);
  const linked = new Map(rows.filter(item => item.measure_id).map(item => [item.measure_id, item]));
  const count = measures.length + manual.length + (legacy ? 1 : 0);
  const first = !count && !measuresLoading && !!actions.data;
  const editingManual = canEdit && (editor?.kind === "manual" || (!editor && first));
  const active = editor?.kind === "adopted"
    ? measures.find(m => m.measure_id === editor.id && m.current_version === editor.version && !linked.has(editor.id))
    : undefined;
  const missing = causes.filter(cause => !rows.some(row => row.verification_id === cause.verification_id));

  useEffect(() => {
    if (editor?.kind === "adopted" && (!active || !actions.data)) {
      setEditor(null);
      setDirty(false);
      setNotice("措施或权限已变化，请重新核对后补充执行信息。");
    }
  }, [editor, active, actions.data]);

  useEffect(() => {
    onPendingChange?.(dirty);
    return () => onPendingChange?.(false);
  }, [dirty, onPendingChange]);

  function finish(saved?: CorrectiveActionRecord) {
    setEditor(null);
    setDirty(false);
    if (saved) {
      setExpanded(saved.action_id);
      actions.refresh();
      onChanged?.();
    }
  }

  function form(measure?: D5Measure) {
    return <ActionForm key={measure?.measure_id ?? "manual"} capaId={capaId}
      measure={measure} owners={owners ?? []} causes={causes}
      loadingChoices={owners === undefined || !verified.data}
      choiceError={choiceError || (!verified.data && !!verified.notice)}
      enabled={!!actions.data} cancelable={!first || dirty} onDirty={() => {
        setDirty(true);
        if (!measure && !editor) setEditor({ kind: "manual" });
      }} onFinish={finish} />;
  }

  function item(index: number, text: ReactNode, action?: CorrectiveActionRecord, measure?: D5Measure) {
    const open = action && expanded === action.action_id;
    const owner = owners?.find(person => person.user_id === action?.owner_id);
    return <article key={measure?.measure_id ?? action!.action_id} className="d5-item">
      <div className="d5-line">
        <Space size={8}>
          <strong>措施 {index + 1}</strong>
          {measure && <Tag color="cyan">已采纳</Tag>}
        </Space>
        <Space size={6} wrap>
          {measure && history?.(measure)}
          {action && <Button type="link" size="small" aria-expanded={!!open}
            onClick={() => setExpanded(open ? undefined : action.action_id)}>
            {open ? "收起执行信息" : "查看执行信息"}
          </Button>}
          {measure && !action && canEdit && active !== measure && measure.verification_id && measure.current_version &&
            <Button size="small" disabled={!!editor || !actions.data} onClick={() => {
              setEditor({ kind: "adopted", id: measure.measure_id, version: measure.current_version! });
              setNotice("");
            }}>补充执行信息</Button>}
        </Space>
      </div>
      <div className="d5-text">{text}</div>
      {action && <Typography.Text type="secondary">
        {owner?.display_name || owner?.username || "已指定责任人"} · 计划 {action.planned_date} 完成
      </Typography.Text>}
      {open && <dl className="d5-facts">
        <dt>已确认根因</dt><dd>{action.cause ?? causes.find(entry => entry.verification_id === action.verification_id)?.root_cause_text ?? "关联 D4 验证记录"}</dd>
        <dt>实施工序或范围</dt><dd>{action.process_step}</dd>
        <dt>验证方法</dt><dd>{action.verification_method}</dd>
      </dl>}
      {measure && active === measure && form(measure)}
    </article>;
  }

  return <section className="d5-measures" data-e2e="d5-corrective-actions">
    <div className="d5-line">
      <Typography.Text strong>{label ?? "永久纠正措施"}</Typography.Text>
      <Space wrap>
        {assistant}
        {canEdit && !!count && !editor && <Button icon={<PlusOutlined aria-hidden="true" />} onClick={() => {
          setEditor({ kind: "manual" });
          setNotice("");
        }}>新增措施</Button>}
      </Space>
    </div>
    {measureNotice && <Alert type="warning" message={measureNotice} />}
    {!actions.data && actions.notice && <Alert type="warning" message="措施执行信息暂时无法读取，请刷新后重试。" />}
    {notice && <Alert type="info" message={notice} closable onClose={() => setNotice("")} />}
    {canEdit && actions.data && !!missing.length && (requiresExecution || !!rows.length) &&
      <Typography.Text type="secondary">还有 {missing.length} 项已确认根因需要登记执行信息。</Typography.Text>}
    {legacy && <article className="d5-item"><Typography.Text type="secondary">历史正文</Typography.Text>{legacy}</article>}
    {measures.map((measure, index) => item(index, measure.final_text, linked.get(measure.measure_id), measure))}
    {manual.map((action, index) => item(measures.length + index, action.description, action))}
    {editingManual && <article className="d5-item">{form()}</article>}
    {!canEdit && first && <Typography.Text type="secondary">暂无永久纠正措施</Typography.Text>}
  </section>;
}

interface ActionFormProps {
  capaId: string;
  measure?: D5Measure;
  owners: CapaParticipant[];
  causes: Pick<Verification, "verification_id" | "root_cause_text">[];
  loadingChoices: boolean;
  choiceError: boolean;
  enabled: boolean;
  cancelable: boolean;
  onDirty: () => void;
  onFinish: (record?: CorrectiveActionRecord) => void;
}

function ActionForm({ capaId, measure, owners, causes, loadingChoices, choiceError, enabled, cancelable, onDirty, onFinish }: ActionFormProps) {
  const requests = useCapaChildRequests(capaId, [measure?.measure_id, measure?.current_version]);
  const [saveError, setSaveError] = useState<string>();
  const [saving, setSaving] = useState(false);
  const [form] = Form.useForm();
  const cause = causes.find(entry => entry.verification_id === measure?.verification_id);
  const save = async (values: CorrectiveActionInput) => {
    if (saving || !enabled || !owners.length || choiceError || loadingChoices) return;
    if (measure ? !cause : !causes.some(entry => entry.verification_id === values.verification_id)) {
      setSaveError("已确认根因已变化，请重新核对。");
      return;
    }
    const request = requests.begin();
    if (!request.current()) return;
    setSaving(true);
    setSaveError(undefined);
    const payload: CorrectiveActionInput = measure ? {
      verification_id: measure.verification_id!, measure_id: measure.measure_id,
      expected_measure_version: measure.current_version!, owner_id: values.owner_id,
      planned_date: values.planned_date, process_step: values.process_step, verification_method: values.verification_method,
    } : values;
    try {
      const record = await recordCorrectiveAction(capaId, payload, request.signal);
      if (request.current()) onFinish(record);
    } catch (error) {
      if (!request.current()) return;
      const detail = isAxiosError(error) ? error.response?.data?.detail : null;
      setSaveError(typeof detail === "string" ? detail : "保存失败，请核对当前措施、权限及填写内容。");
    } finally {
      if (request.current()) setSaving(false);
      request.finish();
    }
  };
  return <Form form={form} layout="vertical" onFinish={save} disabled={saving} onValuesChange={onDirty}>
    {choiceError && <Alert type="error" message="无法读取已确认根因或可选责任人，请刷新后重试。" />}
    {!choiceError && !loadingChoices && !owners.length &&
      <Alert type="warning" message="当前厂线没有可选责任人，请联系管理员核对人员授权。" />}
    {!choiceError && !loadingChoices && (measure ? !cause : !causes.length) &&
      <Alert type="warning" message="没有可用的已确认根因，请核对 D4 验证记录与读取权限。" />}
    {!measure && <Form.Item name="description" label="纠正措施" rules={requiredText}>
      <Input.TextArea rows={3} maxLength={2000} placeholder="填写要采取的措施" />
    </Form.Item>}
    {measure ? <Form.Item label="已确认根因">{cause?.root_cause_text ?? (loadingChoices && !choiceError ? "正在核对关联根因" : "暂不可用")}</Form.Item>
      : !!causes.length && <Form.Item preserve={false} name="verification_id" label="已确认根因" rules={[{ required: true, message: "请选择已确认的根因" }]}>
        <Select showSearch optionFilterProp="label" placeholder="选择 D4 已验证通过的根因"
          options={causes.map(entry => ({ value: entry.verification_id, label: entry.root_cause_text }))} />
      </Form.Item>}
    <div className="d5-grid">
      <Form.Item name="owner_id" label="责任人" rules={[{ required: true, message: "请选择责任人" }]}>
        <Select showSearch optionFilterProp="label" placeholder="选择当前厂线的责任人"
          options={owners.map(person => ({ value: person.user_id, label: person.display_name || person.username }))} />
      </Form.Item>
      <Form.Item name="planned_date" label="计划完成日期" rules={requiredText}>
        <Input type="date" />
      </Form.Item>
    </div>
    <Form.Item name="process_step" label="实施工序或范围" rules={requiredText}><Input maxLength={2000} /></Form.Item>
    <Form.Item name="verification_method" label="验证方法" rules={requiredText}><Input.TextArea rows={2} maxLength={2000} /></Form.Item>
    {saveError && <Alert type="error" message={saveError} />}
    <Space>
      <Button type="primary" htmlType="submit" loading={saving} disabled={!enabled || !owners.length || (measure ? !cause : !causes.length)}>
        {measure ? "保存执行信息" : "保存措施"}
      </Button>
      {cancelable && <Button onClick={() => { form.resetFields(); onFinish(); }}>取消</Button>}
    </Space>
  </Form>;
}
