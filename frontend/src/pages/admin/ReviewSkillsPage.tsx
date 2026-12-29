import { useEffect, useState } from "react";
import { Alert, App, Button, Card, Drawer, Form, Input, Table } from "antd";
import { useTranslation } from "react-i18next";
import client from "../../api/client";
import type { ReviewSkill } from "../../types";

export default function ReviewSkillsPage() {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const [loading, setLoading] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [skills, setSkills] = useState<ReviewSkill[]>([]);
  const [editing, setEditing] = useState<ReviewSkill | null>(null);
  const [content, setContent] = useState("");
  const [saving, setSaving] = useState(false);

  const load = async () => {
    setLoading(true);
    try {
      const { data } = await client.get<ReviewSkill[]>("/admin/review-skills");
      setSkills(data);
      setLoadFailed(false);
    } catch {
      setLoadFailed(true);
    } finally {
      setLoading(false);
    }
  };
  useEffect(() => { void load(); }, []);

  const openEdit = (s: ReviewSkill) => { setEditing(s); setContent(s.content); };
  const save = async () => {
    if (!editing || saving || !content.trim()) return;
    setSaving(true);
    try {
      const { data } = await client.put<ReviewSkill>(`/admin/review-skills/${editing.name}`, { content });
      setSkills(rows => rows.map(row => row.name === editing.name ? data : row));
      message.success(t("admin:reviewSkills.saved"));
      setEditing(null);
    } catch {
      message.error(t("admin:reviewSkills.saveFailed"));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Card title={t("admin:reviewSkills.title")}>
      {loadFailed && (
        <Alert type="error" message={t("admin:reviewSkills.loadFailed")}
          action={<Button loading={loading} onClick={load}>{t("admin:reviewSkills.retry")}</Button>} />
      )}
      <Table loading={loading} scroll={{ x: "max-content" }} dataSource={skills} rowKey="skill_id" columns={[
        { title: "name", dataIndex: "name" },
        { title: "version", dataIndex: "version" },
        { title: "tenant", dataIndex: "tenant_schema" },
        { title: "action", fixed: "right", width: 96, render: (_, r) => <Button onClick={() => openEdit(r)}>{t("admin:reviewSkills.edit")}</Button> },
      ]} />
      <Drawer open={editing !== null} onClose={() => { if (!saving) setEditing(null); }} closable={!saving} title={t("admin:reviewSkills.edit")} width={600}
        extra={<Button type="primary" disabled={!content.trim()} loading={saving} onClick={save}>{t("admin:reviewSkills.save")}</Button>}>
        <Form layout="vertical">
          <Form.Item label={t("admin:reviewSkills.content")}>
            <Input.TextArea disabled={saving} value={content} onChange={(e) => setContent(e.target.value)} rows={20} />
          </Form.Item>
        </Form>
      </Drawer>
    </Card>
  );
}
