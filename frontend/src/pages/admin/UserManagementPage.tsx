import { useState, useEffect, useCallback } from "react";
import { Table, Button, Modal, Form, Input, Select, Tag, Space, App, Switch } from "antd";
import { useTranslation } from "react-i18next";
import { PlusOutlined, EditOutlined } from "@ant-design/icons";
import { PageShell } from "../../components/design";
import {
  listUsers, registerUser, updateUser, deleteUser, listAssignableRoles, listFactories,
} from "../../api/auth";
import { useAuthStore } from "../../store/authStore";
import { listAssignmentCandidates } from "../../api/productLine";
import type { User, AssignableRoleOption, RegisterRequest, UserUpdateRequest, Factory, ProductLine } from "../../types";

/**
 * 把后端 422/400 错误转成可渲染字符串（同创建弹窗）。避免 React 因对象子节点崩溃。
 */
function formatRegisterError(e: unknown): string {
  const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((d) => (typeof (d as { msg?: string })?.msg === "string" ? (d as { msg: string }).msg : ""))
      .filter(Boolean)
      .join("; ");
  }
  return "";
}

const NONE_DEFAULT = "__none__"; // Select 值代表 default_factory_id = null

export default function UserManagementPage() {
  const { t } = useTranslation("users");
  const { message, modal } = App.useApp();
  const meId = useAuthStore((s) => s.user?.user_id);
  const [rows, setRows] = useState<User[]>([]);
  const [roles, setRoles] = useState<AssignableRoleOption[]>([]);
  const [factories, setFactories] = useState<Factory[]>([]);
  const [productLines, setProductLines] = useState<ProductLine[]>([]);
  const [loading, setLoading] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [editOpen, setEditOpen] = useState(false);
  const [editing, setEditing] = useState<User | null>(null);
  const [saving, setSaving] = useState(false);
  const [editFactoryIds, setEditFactoryIds] = useState<string[]>([]);
  const [createFactoryIds, setCreateFactoryIds] = useState<string[]>([]);
  const [createForm] = Form.useForm();
  const [editForm] = Form.useForm();
  const editLineCodes: string[] = Form.useWatch("product_line_codes", editForm) ?? [];

  const load = useCallback(async () => {
    setLoading(true);
    try { setRows(await listUsers()); } finally { setLoading(false); }
  }, []);

  const loadOptions = useCallback(async () => {
    try { setRoles(await listAssignableRoles()); } catch { /* ignore */ }
    try {
      const activeFactories = (await listFactories()).filter((factory) => factory.is_active);
      setFactories(activeFactories);
      const scopes = await Promise.allSettled(activeFactories.map((factory) => listAssignmentCandidates(factory.id)));
      setProductLines(scopes.flatMap((result) => result.status === "fulfilled" ? result.value : []));
    } catch { /* ignore */ }
  }, []);

  useEffect(() => { load(); loadOptions(); }, [load, loadOptions]);

  const onSubmitCreate = async () => {
    const values = await createForm.validateFields();
    const payload: RegisterRequest = {
      ...values,
      display_name: values.display_name?.trim() || undefined,
      email: values.email?.trim() || undefined,
      default_factory_id: values.default_factory_id === NONE_DEFAULT ? null : values.default_factory_id,
    };
    try {
      await registerUser(payload);
      message.success(t("messages.created"));
      setCreateFactoryIds([]);
      setCreateOpen(false); createForm.resetFields(); await load();
    } catch (e) {
      message.error(formatRegisterError(e) || t("messages.createFailed"));
    }
  };

  const openEdit = (u: User) => {
    setEditing(u);
    const factoryIds = (u.factories || []).map((f) => f.id);
    setEditFactoryIds(factoryIds);
    const defaultId = u.factory_scope?.default_factory_id ?? null;
    editForm.setFieldsValue({
      display_name: u.display_name ?? "",
      email: u.email ?? "",
      role_key: u.role_key,
      is_active: u.is_active,
      factory_ids: factoryIds,
      default_factory_id: defaultId ?? NONE_DEFAULT,
      product_line_codes: u.bypass_row_level_security ? [] : u.product_lines.map((line) => line.product_line_code),
      reason: "",
      password: "",
    });
    setEditOpen(true);
  };

  const onSubmitEdit = async () => {
    if (!editing) return;
    const values = await editForm.validateFields();
    const payload: UserUpdateRequest = { expected_version: editing.updated_at ?? undefined };
    if ((values.display_name ?? "") !== (editing.display_name ?? ""))
      payload.display_name = (values.display_name as string)?.trim() || null;
    if ((values.email ?? "") !== (editing.email ?? ""))
      payload.email = (values.email as string)?.trim() || null;
    if (values.role_key !== editing.role_key) payload.role_key = values.role_key;
    if (values.is_active !== editing.is_active) payload.is_active = values.is_active;
    const newFactoryIds = (values.factory_ids as string[]) || [];
    const oldFactoryIds = (editing.factories || []).map((f) => f.id);
    const setChanged = JSON.stringify([...newFactoryIds].sort()) !== JSON.stringify([...oldFactoryIds].sort());
    if (setChanged) payload.factory_ids = newFactoryIds;
    const newLines = (values.product_line_codes as string[] | undefined) ?? [];
    const oldLines = editing.bypass_row_level_security ? [] : editing.product_lines.map((line) => line.product_line_code);
    if (newLines.length !== oldLines.length || newLines.some((line) => !oldLines.includes(line))) {
      payload.product_line_codes = newLines;
    }
    const newDefault = values.default_factory_id === NONE_DEFAULT ? null : values.default_factory_id;
    const oldDefault = editing.factory_scope?.default_factory_id ?? null;
    if (newDefault !== oldDefault) payload.default_factory_id = newDefault;
    if (values.password && values.password.trim()) payload.password = values.password;
    if (values.reason?.trim()) payload.reason = values.reason.trim();

    setSaving(true);
    try {
      await updateUser(editing.user_id, payload);
      message.success(t("messages.updated"));
      setEditOpen(false); setEditing(null); await load();
    } catch (e) {
      message.error(formatRegisterError(e) || t("messages.updateFailed"));
    } finally {
      setSaving(false);
    }
  };

  const onToggleActive = async (u: User) => {
    try {
      await updateUser(u.user_id, { is_active: !u.is_active, expected_version: u.updated_at ?? undefined });
      message.success(t("messages.updated"));
      await load();
    } catch (e) {
      message.error(formatRegisterError(e) || t("messages.updateFailed"));
    }
  };

  const onDelete = (u: User) => {
    modal.confirm({
      title: t("confirmDeleteTitle"),
      content: t("confirmDeleteContent"),
      onOk: async () => {
        try {
          await deleteUser(u.user_id);
          message.success(t("messages.deleted"));
          await load();
        } catch (e) {
          message.error(formatRegisterError(e) || t("messages.deleteFailed"));
        }
      },
    });
  };

  const columns = [
    { title: t("fields.username"), dataIndex: "username" },
    { title: t("fields.display_name"), dataIndex: "display_name" },
    { title: t("fields.email"), dataIndex: "email" },
    { title: t("fields.role_key"), dataIndex: "role_key" },
    {
      title: t("fields.is_active"), dataIndex: "is_active",
      render: (v: boolean) => <Tag color={v ? "green" : "default"}>{v ? t("active") : t("inactive")}</Tag>,
    },
    {
      title: t("fields.factories"), dataIndex: "factories",
      render: (fs?: { code?: string }[]) => (fs || []).map((f) => f.code).join(", "),
    },
    {
      title: t("actions"), key: "actions", width: 220,
      render: (_: unknown, u: User) => {
        const isSelf = u.user_id === meId;
        return (
          <Space>
            <Button size="small" icon={<EditOutlined />} onClick={() => openEdit(u)}>{t("edit")}</Button>
            <Button size="small" disabled={isSelf} onClick={() => onToggleActive(u)}>
              {u.is_active ? t("deactivate") : t("activate")}
            </Button>
            <Button size="small" danger disabled={isSelf} onClick={() => onDelete(u)}>{t("delete")}</Button>
          </Space>
        );
      },
    },
  ];

  const factoryOptions = factories.map((f) => ({ value: f.id, label: `${f.code} - ${f.name}` }));
  const defaultOptions = (selected: string[]) => [
    { value: NONE_DEFAULT, label: t("noDefaultFactory") },
    ...factoryOptions.filter((factory) => selected.includes(factory.value)),
  ];
  const lineOptions = (selected: string[]) => productLines
    .filter((line) => line.is_active && line.factory_id && selected.includes(line.factory_id))
    .map((line) => ({
      value: line.code,
      label: [factories.find((factory) => factory.id === line.factory_id)?.name, `${line.name} (${line.code})`].filter(Boolean).join(" · "),
    }));
  const preserveSelectedScope = (form: typeof editForm, selected: string[]) => {
    if (productLines.length > 0) {
      const available = new Set(lineOptions(selected).map((line) => line.value));
      const current = (form.getFieldValue("product_line_codes") as string[] | undefined) ?? [];
      form.setFieldValue("product_line_codes", current.filter((line) => available.has(line)));
    }
    if (!selected.includes(form.getFieldValue("default_factory_id"))) form.setFieldValue("default_factory_id", NONE_DEFAULT);
  };
  const factoryLabel = (id: string) => factories.find((item) => item.id === id)?.name ?? id;
  const lineLabel = (code: string) => productLines.find((item) => item.code === code)?.name ?? code;
  const originalFactories = (editing?.factories ?? []).map((factory) => factory.id);
  const originalLines = editing?.bypass_row_level_security ? [] : (editing?.product_lines ?? []).map((line) => line.product_line_code);
  const scopeChanges = [
    { label: t("scopeAdded", "新增"), names: [
      ...editFactoryIds.filter((id) => !originalFactories.includes(id)).map(factoryLabel),
      ...editLineCodes.filter((code) => !originalLines.includes(code)).map(lineLabel),
    ] },
    { label: t("scopeKept", "保留"), names: [
      ...editFactoryIds.filter((id) => originalFactories.includes(id)).map(factoryLabel),
      ...editLineCodes.filter((code) => originalLines.includes(code)).map(lineLabel),
    ] },
    { label: t("scopeRemoved", "撤销"), names: [
      ...originalFactories.filter((id) => !editFactoryIds.includes(id)).map(factoryLabel),
      ...originalLines.filter((code) => !editLineCodes.includes(code)).map(lineLabel),
    ] },
  ];

  return (
    <PageShell title={t("title")}>
      <Space style={{ marginBottom: 16 }}>
        <Button type="primary" icon={<PlusOutlined />} onClick={() => setCreateOpen(true)}>{t("create")}</Button>
      </Space>
      <Table rowKey="user_id" columns={columns} dataSource={rows} loading={loading} pagination={{ pageSize: 20 }} />

      {/* Body-mounted Select menus must see the final field position even on the first click. */}
      <Modal transitionName="ant-fade" title={t("createModalTitle")} open={createOpen} onOk={onSubmitCreate} onCancel={() => setCreateOpen(false)} destroyOnHidden>
        <Form form={createForm} layout="vertical" initialValues={{ is_active: true }} onValuesChange={(changes) => {
          if ("factory_ids" in changes) {
            const selected = (changes.factory_ids as string[] | undefined) ?? [];
            setCreateFactoryIds(selected);
            preserveSelectedScope(createForm, selected);
          }
        }}>
          <Form.Item name="username" label={t("fields.username")} rules={[{ required: true }]}><Input /></Form.Item>
          <Form.Item name="password" label={t("fields.password")} rules={[{ required: true }]}><Input.Password /></Form.Item>
          <Form.Item name="display_name" label={t("fields.display_name")}><Input /></Form.Item>
          <Form.Item name="email" label={t("fields.email")}><Input /></Form.Item>
          <Form.Item name="role_key" label={t("fields.role_key")} rules={[{ required: true }]}>
            <Select options={roles.map((r) => ({ value: r.role_key, label: r.name_zh || r.role_key }))} />
          </Form.Item>
          <Form.Item name="is_active" label={t("fields.is_active")} valuePropName="checked"><Switch /></Form.Item>
          <Form.Item name="factory_ids" label={t("fields.factories")}>
            <Select mode="multiple" options={factoryOptions} />
          </Form.Item>
          <Form.Item name="default_factory_id" label={t("fields.defaultFactory")}>
            <Select options={defaultOptions(createFactoryIds)} />
          </Form.Item>
          <Form.Item name="product_line_codes" label={t("fields.productLines", "授权产品线")}>
            <Select mode="multiple" options={lineOptions(createFactoryIds)} disabled={createFactoryIds.length === 0} />
          </Form.Item>
        </Form>
      </Modal>

      <Modal transitionName="ant-fade" title={t("editModalTitle")} open={editOpen} onOk={onSubmitEdit} onCancel={() => { setEditOpen(false); setEditing(null); }}
        confirmLoading={saving} destroyOnHidden>
        <Form form={editForm} layout="vertical" onValuesChange={(changed) => {
          if ("factory_ids" in changed) {
            const selected = (changed.factory_ids as string[] | undefined) ?? [];
            setEditFactoryIds(selected);
            preserveSelectedScope(editForm, selected);
          }
        }}>
          <Form.Item name="display_name" label={t("fields.display_name")}><Input /></Form.Item>
          <Form.Item name="email" label={t("fields.email")}><Input /></Form.Item>
          <Form.Item name="role_key" label={t("fields.role_key")} rules={[{ required: true }]}>
            <Select options={roles.map((r) => ({ value: r.role_key, label: r.name_zh || r.role_key }))} />
          </Form.Item>
          <Form.Item name="is_active" label={t("fields.is_active")} valuePropName="checked"><Switch /></Form.Item>
          <Form.Item name="factory_ids" label={t("fields.factories")}>
            <Select mode="multiple" options={factoryOptions} placeholder="" />
          </Form.Item>
          <Form.Item name="default_factory_id" label={t("fields.defaultFactory")}>
            <Select options={defaultOptions(editFactoryIds)} />
          </Form.Item>
          <Form.Item name="product_line_codes" label={t("fields.productLines", "授权产品线")}>
            <Select mode="multiple" options={lineOptions(editFactoryIds)} disabled={editFactoryIds.length === 0} />
          </Form.Item>
          <section role="region" aria-label={t("scopePreview", "授权变更预览")} style={{ marginBottom: 16 }}>
            {scopeChanges.filter(({ names }) => names.length > 0).map(({ label, names }) => (
              <div key={label}>{label} {names.join("、")}</div>
            ))}
            {editFactoryIds.length === 0 && <div>{t("noAssignedFactory", "未分配工厂")}</div>}
            {editLineCodes.length === 0 && <div>{t("noAssignedProductLine", "未分配产品线")}</div>}
          </section>
          <Form.Item name="reason" label={t("fields.changeReason", "变更原因")}>
            <Input.TextArea rows={2} maxLength={1000} />
          </Form.Item>
          <Form.Item name="password" label={t("fields.password")} extra={t("passwordHint")}>
            <Input.Password placeholder={t("passwordHint")} />
          </Form.Item>
        </Form>
      </Modal>
    </PageShell>
  );
}
