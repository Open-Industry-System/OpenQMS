import { useEffect, useState } from "react";
import {
  App, Button, Checkbox, DatePicker, Form, Input, InputNumber, Modal, Select, Space, Tabs, Tag, Typography,
} from "antd";
import dayjs, { type Dayjs } from "dayjs";
import {
  listInternalAuditVerifications, recordInternalAuditVerification, saveInternalAuditFollowUp, updateAuditFinding,
  type InternalAuditVerification, type InternalAuditVerificationInput,
} from "../../api/audit";
import type { AuditFinding, User } from "../../types";

type Participant = Pick<User, "user_id" | "username" | "display_name">;
type Assignment = Omit<NonNullable<AuditFinding["follow_up"]>, "due_date"> & { due_date?: Dayjs; reason?: string };
type Correction = { root_cause: string; corrective_action: string };
type Verification = Omit<InternalAuditVerificationInput, "implementation" | "records"> & {
  implementation: Omit<InternalAuditVerificationInput["implementation"], "effective_date"> & { effective_date: Dayjs };
  records: (Omit<InternalAuditVerificationInput["records"][number], "measured_at"> & { measured_at: Dayjs })[];
};
const shifts = [
  { value: "day", label: "白班" },
  { value: "handover", label: "交接班" },
  { value: "night", label: "夜班" },
];
const requiredText = [{ required: true, whitespace: true }];
const required = [{ required: true }];
const getError = (error: unknown, fallback: string) => {
  const detail = (error as { response?: { data?: { detail?: unknown } } }).response?.data?.detail;
  return typeof detail === "string" ? detail : fallback;
};

export default function InternalAuditFindingActions({ finding, participants, canEdit, onClose, onSaved }: {
  finding: AuditFinding;
  participants: Participant[];
  canEdit: boolean;
  onClose: () => void;
  onSaved: () => void;
}) {
  const { message } = App.useApp();
  const [history, setHistory] = useState<InternalAuditVerification[]>([]);
  const [correction] = Form.useForm<Correction>();
  const [assignment] = Form.useForm<Assignment>();
  const [verification] = Form.useForm<Verification>();
  const needsAction = finding.finding_type === "major_nc" || finding.finding_type === "minor_nc";
  const deadline = finding.follow_up?.due_date ?? finding.due_date;
  const actionRequired = Form.useWatch("action_required", assignment) ?? needsAction;
  const assignee = Form.useWatch("assignee_id", assignment);
  const transferred = Boolean(finding.follow_up?.assignee_id && finding.follow_up.assignee_id !== assignee);
  const participantsById = Object.fromEntries(participants.map(person => [person.user_id, person.display_name || person.username]));

  useEffect(() => {
    let active = true;
    listInternalAuditVerifications(finding.finding_id).then(rows => {
      if (active) setHistory(rows);
    }).catch(error => {
      if (active) message.error(getError(error, "加载有效性验证记录失败"));
    });
    return () => { active = false; };
  }, [finding.finding_id, message]);

  const saveCorrection = async (fields: Correction) => {
    try {
      await updateAuditFinding(finding.finding_id, fields);
      message.success("已保存整改内容");
      onSaved();
    } catch (error) {
      message.error(getError(error, "保存整改内容失败"));
    }
  };

  const saveAssignment = async (fields: Assignment) => {
    try {
      await saveInternalAuditFollowUp(finding.finding_id, { ...fields, due_date: fields.due_date?.format("YYYY-MM-DD") });
      message.success(fields.action_required ? "已保存整改任务" : "已保存评估结论");
      onSaved();
    } catch (error) {
      message.error(getError(error, "保存整改任务失败"));
    }
  };

  const saveVerification = async (fields: Verification) => {
    try {
      const attempt = await recordInternalAuditVerification(finding.finding_id, {
        ...fields,
        implementation: { ...fields.implementation, effective_date: fields.implementation.effective_date.format("YYYY-MM-DD") },
        records: (fields.records || []).map(record => ({ ...record, measured_at: record.measured_at.format() })),
      });
      setHistory(rows => [...rows, attempt]);
      if (attempt.result === "passed") message.success("有效性验证通过");
      else message.warning("验证未通过，已保存实测记录并退回整改");
      verification.resetFields();
      onSaved();
    } catch (error) {
      message.error(getError(error, "保存有效性验证失败"));
    }
  };

  return (
    <Modal title={finding.finding_no ? `${finding.finding_no} 整改与验证` : "发现项整改与验证"}
      open onCancel={onClose} footer={<Button onClick={onClose}>返回发现项</Button>} width={740}>
      <Tabs items={[
        {
          key: "correction", label: "整改内容",
          children: <Form form={correction} layout="vertical" disabled={!canEdit} onFinish={saveCorrection}
            initialValues={{ root_cause: finding.root_cause, corrective_action: finding.corrective_action }}>
            <Form.Item name="root_cause" label="根本原因" rules={requiredText}><Input.TextArea rows={2} /></Form.Item>
            <Form.Item name="corrective_action" label="纠正措施" rules={requiredText}><Input.TextArea rows={2} /></Form.Item>
            {canEdit && <Button type="primary" htmlType="submit">保存整改内容</Button>}
          </Form>,
        },
        {
          key: "assignment", label: "责任人与任务",
          children: <Form form={assignment} layout="vertical" disabled={!canEdit} onFinish={saveAssignment}
            initialValues={{
              ...finding.follow_up, action_required: finding.follow_up?.action_required ?? needsAction,
              assignee_id: finding.follow_up?.assignee_id ?? finding.assignee_id, due_date: deadline ? dayjs(deadline) : undefined,
            }}>
            <Form.Item name="action_required" valuePropName="checked"><Checkbox disabled={needsAction}>需要整改</Checkbox></Form.Item>
            {actionRequired && <>
              <Form.Item name="assignee_id" label="整改责任人" rules={required}>
                <Select options={Object.entries(participantsById).map(([value, label]) => ({ value, label }))} />
              </Form.Item>
              <Form.Item name="due_date" label="整改期限" rules={required}><DatePicker /></Form.Item>
              <Form.Item name="next_action" label="下一步" rules={requiredText}><Input /></Form.Item>
              {transferred && <Form.Item name="reason" label="改派原因" rules={requiredText}><Input /></Form.Item>}
            </>}
            <Form.Item name="assessment" label="评估结论" rules={requiredText}><Input.TextArea rows={2} /></Form.Item>
            {canEdit && <Button type="primary" htmlType="submit">保存任务与评估</Button>}
          </Form>,
        },
        {
          key: "verification", label: "有效性验证",
          children: <Space direction="vertical" style={{ width: "100%" }}>
            {history.map(attempt => <Space wrap key={attempt.verification_id}>
              <Tag color={attempt.result === "passed" ? "green" : "red"}>{attempt.result === "passed" ? "通过" : "未通过"}</Tag>
              <Typography.Text>{dayjs(attempt.verified_at).format("YYYY-MM-DD HH:mm")}</Typography.Text>
              <Typography.Text>{participantsById[attempt.verified_by] || attempt.verified_by}</Typography.Text>
              <Typography.Text type="secondary">{attempt.records.length} 条实测记录</Typography.Text>
            </Space>)}
            {canEdit && <Form form={verification} layout="vertical" onFinish={saveVerification}
              initialValues={{
                criteria: { minimum_changeovers: 3, process_code: finding.process_code, shift: finding.shift },
                release_block_check: { blocked_before_inspection: false },
              }}>
              <Typography.Title level={5}>措施执行凭据</Typography.Title>
              <Space wrap>
                <Form.Item name={["implementation", "document_no"]} label="受控文件编号" rules={requiredText}><Input /></Form.Item>
                <Form.Item name={["implementation", "version"]} label="文件版本" rules={requiredText}><Input /></Form.Item>
                <Form.Item name={["implementation", "effective_date"]} label="生效日期" rules={required}><DatePicker /></Form.Item>
                <Form.Item name={["implementation", "reference"]} label="实施记录编号" rules={requiredText}><Input /></Form.Item>
              </Space>
              <Typography.Title level={5}>验证准则</Typography.Title>
              <Space wrap>
                <Form.Item name={["criteria", "process_code"]} label="验证工序" rules={requiredText}><Input /></Form.Item>
                <Form.Item name={["criteria", "shift"]} label="验证班次" rules={required}><Select options={shifts} style={{ width: 100 }} /></Form.Item>
                <Form.Item name={["criteria", "spec_revision"]} label="检验规格版次" rules={requiredText}><Input /></Form.Item>
                <Form.Item name={["criteria", "minimum_changeovers"]} label="最低换模次数" rules={required}><InputNumber min={1} precision={0} /></Form.Item>
                <Form.Item name={["criteria", "lower_limit_mm"]} label="下限 mm" rules={required}><InputNumber /></Form.Item>
                <Form.Item name={["criteria", "upper_limit_mm"]} label="上限 mm" rules={required}><InputNumber /></Form.Item>
              </Space>
              <Typography.Title level={5}>实际取证</Typography.Title>
              <Form.List name="records">
                {(fields, { add, remove }) => <>
                  {fields.map(({ key, name }) => <Space key={key} wrap align="start">
                    <Form.Item name={[name, "changeover_id"]} label="样本编号" rules={requiredText}><Input /></Form.Item>
                    <Form.Item name={[name, "process_code"]} label="实际工序" rules={requiredText}><Input /></Form.Item>
                    <Form.Item name={[name, "shift"]} label="实际班次" rules={required}><Select options={shifts} style={{ width: 100 }} /></Form.Item>
                    <Form.Item name={[name, "spec_revision"]} label="实际规格版次" rules={requiredText}><Input /></Form.Item>
                    <Form.Item name={[name, "measured_at"]} label="实测时间" rules={required}><DatePicker showTime /></Form.Item>
                    <Form.Item name={[name, "outer_diameter_mm"]} label="实测外径 mm" rules={required}><InputNumber /></Form.Item>
                    <Form.Item name={[name, "reference"]} label="原始记录编号" rules={requiredText}><Input /></Form.Item>
                    <Button danger type="text" onClick={() => remove(name)}>移除这条样本</Button>
                  </Space>)}
                  <Button type="dashed" onClick={() => add()}>添加实测记录</Button>
                </>}
              </Form.List>
              <Form.Item name={["release_block_check", "reference"]} label="放行联锁试验记录编号" rules={requiredText}>
                <Input />
              </Form.Item>
              <Form.Item name={["release_block_check", "blocked_before_inspection"]} valuePropName="checked">
                <Checkbox>首件检查完成之前禁止放行</Checkbox>
              </Form.Item>
              <Button type="primary" htmlType="submit">登记验证结果</Button>
            </Form>}
            {!canEdit && history.length === 0 && <Typography.Text type="secondary">暂无有效性验证记录</Typography.Text>}
          </Space>,
        },
      ]} />
    </Modal>
  );
}
