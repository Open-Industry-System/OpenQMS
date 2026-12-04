import { useState } from "react";
import { App, Button, Card, Form, Input, Modal, Select, Space, Tag, Typography } from "antd";
import { DownloadOutlined } from "@ant-design/icons";
import dayjs from "dayjs";
import type { AuditFinding, AuditPlan, InternalAuditReport, InternalAuditReportInput, User } from "../../types";
import { downloadInternalAuditReport, publishInternalAuditReport, saveInternalAuditReport } from "../../api/audit";

type Participant = Pick<User, "user_id" | "username" | "display_name">;

interface Props {
  plan: AuditPlan;
  findings: AuditFinding[];
  reports: InternalAuditReport[];
  participants: Participant[];
  canEdit: boolean;
  canSign: boolean;
  onSaved: () => void;
}

function reportScope(plan: AuditPlan): Pick<InternalAuditReportInput, "actual_scope" | "uncovered_scope"> {
  const actual = new Map<string, InternalAuditReportInput["actual_scope"][number]>();
  const missing = new Map<string, InternalAuditReportInput["uncovered_scope"][number]>();
  for (const item of plan.checklist) {
    if (!item.process_code || !item.shift) continue;
    const scope = { process_code: item.process_code, shift: item.shift };
    const key = JSON.stringify(scope);
    if (item.result === "not_covered" && item.limitation_reason && item.follow_up_due_date) {
      missing.set(key, { ...scope, reason: item.limitation_reason, follow_up_due_date: item.follow_up_due_date });
    } else if (["conforming", "nonconforming", "符合", "不符合"].includes(item.result) && (item.samples?.length || item.evidence)) {
      actual.set(key, scope);
    }
  }
  for (const key of missing.keys()) actual.delete(key);
  return { actual_scope: [...actual.values()], uncovered_scope: [...missing.values()] };
}

export default function InternalAuditReportActions({
  plan, findings, reports, participants, canEdit, canSign, onSaved,
}: Props) {
  const { message } = App.useApp();
  const [form] = Form.useForm<{ conclusion: string; change_reason?: string }>();
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [recipients, setRecipients] = useState<string[]>([plan.created_by]);
  const latest = reports[reports.length - 1];
  const latestSigned = [...reports].reverse().find(report => report.status === "published");
  const draft = latest?.status === "draft" ? latest : undefined;
  const labelFor = (person: Participant) => person.display_name || person.username;
  const namedRecipient = (id: string) => {
    const person = participants.find(item => item.user_id === id);
    return person ? labelFor(person) : id;
  };

  const startDraft = () => {
    form.setFieldsValue({ conclusion: latest?.conclusion || "", change_reason: draft?.change_reason });
    setEditing(true);
  };

  const save = async (values: { conclusion: string; change_reason?: string }) => {
    setBusy(true);
    try {
      await saveInternalAuditReport(plan.audit_id, {
        ...reportScope(plan),
        ...values,
        criteria_version: plan.audit_criteria,
        finding_ids: findings.map(finding => finding.finding_id),
        report_date: dayjs().format("YYYY-MM-DD"),
        supersedes_version: latestSigned?.version,
      });
      message.success("已保存审核报告草稿");
      setEditing(false);
      onSaved();
    } catch (error) {
      const detail = (error as { response?: { data?: { detail?: string } } }).response?.data?.detail;
      message.error(detail || "保存审核报告失败");
    } finally {
      setBusy(false);
    }
  };

  const publish = async () => {
    if (!draft) return;
    setBusy(true);
    try {
      await publishInternalAuditReport(plan.audit_id, draft.version, recipients);
      message.success("审核报告已签发");
      onSaved();
    } catch (error) {
      const detail = (error as { response?: { data?: { detail?: string } } }).response?.data?.detail;
      message.error(detail || "签发审核报告失败");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card size="small" style={{ marginBottom: 16 }}>
      <Space direction="vertical" size="middle">
        {latest ? (
          <Space wrap>
            <Tag color={latest.status === "published" ? "green" : "gold"}>
              {latest.status === "published" ? "已签发" : "草稿"} · V{latest.version}
            </Tag>
            <Typography.Text>{latest.conclusion}</Typography.Text>
            {latest.published_at && <Typography.Text type="secondary">{dayjs(latest.published_at).format("YYYY-MM-DD HH:mm")}</Typography.Text>}
          </Space>
        ) : <Typography.Text type="secondary">暂无正式审核报告</Typography.Text>}
        {latest?.uncovered_scope.map(item => (
          <Typography.Text key={`${item.process_code}-${item.shift}`}>
            {item.process_code} {item.shift} 未覆盖，{item.reason}。补审期限 {item.follow_up_due_date}
          </Typography.Text>
        ))}
        <Space wrap>
          {canEdit && plan.status === "in_progress" && (
            <Button onClick={startDraft}>{draft ? "更新草稿" : latestSigned ? "修订审核报告" : "起草审核报告"}</Button>
          )}
          {canSign && draft && plan.status === "in_progress" && (
            <>
              <Select
                aria-label="接收管理者"
                placeholder="选择接收管理者"
                mode="multiple"
                value={recipients}
                onChange={setRecipients}
                style={{ minWidth: 240 }}
                options={Array.from(new Set([...participants.map(person => person.user_id), ...recipients])).map(id => ({
                  value: id, label: namedRecipient(id),
                }))}
              />
              <Button type="primary" loading={busy} disabled={recipients.length === 0} onClick={publish}>签发审核报告</Button>
            </>
          )}
          {latestSigned && (
            <Button icon={<DownloadOutlined />} onClick={() => downloadInternalAuditReport(plan.audit_id, plan.plan_no)
              .catch(() => message.error("下载正式审核证据包失败"))}>
              下载 Excel 证据包
            </Button>
          )}
        </Space>
        {reports.length > 1 && (
          <Typography.Text type="secondary">
            签发历史 {reports.filter(report => report.status === "published").map(report => `V${report.version}`).join("、")}
          </Typography.Text>
        )}
      </Space>
      <Modal title={draft ? "更新审核报告草稿" : "起草审核报告"} open={editing} confirmLoading={busy}
        onOk={() => form.submit()} onCancel={() => setEditing(false)}>
        <Form form={form} layout="vertical" onFinish={save}>
          <Form.Item name="conclusion" label="审核结论" rules={[{ required: true, whitespace: true }]}>
            <Input.TextArea rows={3} />
          </Form.Item>
          {latestSigned && (
            <Form.Item name="change_reason" label="修订原因" rules={[{ required: true, whitespace: true }]}>
              <Input.TextArea rows={2} />
            </Form.Item>
          )}
        </Form>
      </Modal>
    </Card>
  );
}
