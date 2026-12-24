import { useState, useEffect, useRef } from 'react';
import { Form, Input, Select, Button, App, Row, Col, Space, Spin } from 'antd';
import { RestOutlined, SaveOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import type { AqlConfig } from '../../types';
import { listAqlConfigs, updateAqlConfig, resetAqlConfigs } from '../../api/iqcAql';
import { useAuthStore } from '../../store/authStore';
import { usePermission } from '../../hooks/usePermission';
import { listProductLines } from '../../api/productLine';
import { PageShell, DataCard } from '../../components/design';

export default function AqlConfigPage() {
  const { t } = useTranslation('iqc');
  const { t: tc } = useTranslation('common');
  const { message, modal } = App.useApp();
  const factory = useAuthStore((s) => s.currentFactoryId);
  const { canAdmin } = usePermission();
  const [lines, setLines] = useState<string[]>([]);
  const request = useRef(0);
  const [configs, setConfigs] = useState<AqlConfig[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [productLine, setProductLine] = useState<string | undefined>();
  const [form] = Form.useForm();

  const isAdmin = canAdmin('iqc');
  const globalAdmin = canAdmin('group');
  const selectedLine = lines.includes(productLine ?? '') ? productLine : undefined;
  const canSave = isAdmin && !!(selectedLine || globalAdmin);

  useEffect(() => {
    let current = true;
    setLines([]);
    setProductLine(undefined);
    if (isAdmin) {
      listProductLines(true, factory ?? undefined).then((items) => {
        if (current) setLines(items.map((line) => line.code));
      }).catch(() => { if (current) message.error(t('messages.loadConfigFailed')); });
    }
    return () => { current = false; };
  }, [factory, isAdmin, message, t]);

  const fetchConfigs = async (pl?: string) => {
    const ticket = ++request.current;
    setConfigs([]);
    form.resetFields();
    if (!isAdmin || (!pl && !globalAdmin)) {
      setLoading(false);
      return;
    }
    setLoading(true);
    try {
      const data = await listAqlConfigs(pl);
      if (request.current !== ticket) return;
      const rows = new Map(data.filter((c) => c.product_line_code === null).map((c) => [c.config_key, c]));
      if (pl) {
        data.filter((c) => c.product_line_code === pl).forEach((c) => rows.set(c.config_key, c));
      }
      setConfigs([...rows.values()]);
      form.setFieldsValue(Object.fromEntries([...rows].map(([key, c]) => [key, c.config_value])));
    } catch {
      if (request.current === ticket) message.error(t('messages.loadConfigFailed'));
    } finally {
      if (request.current === ticket) setLoading(false);
    }
  };

  useEffect(() => {
    fetchConfigs(selectedLine);
    return () => { request.current++; };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedLine, factory, isAdmin, globalAdmin]);

  if (!isAdmin) {
    return (
      <PageShell title={t('pageTitle.aqlConfig')}>
        <DataCard title="">
          <div style={{ textAlign: 'center', padding: 48, color: '#999' }}>{t('messages.adminOnly')}</div>
        </DataCard>
      </PageShell>
    );
  }

  const handleSave = async () => {
    if (!canSave || loading) return;
    const ticket = request.current;
    try {
      const values = await form.validateFields();
      setSaving(true);
      // Only save changed values
      const updates = configs.filter((c) => c.is_editable && values[c.config_key] !== c.config_value);
      await Promise.all(updates.map((c) => updateAqlConfig(c.config_key, { config_value: values[c.config_key] }, selectedLine)));
      message.success(t('messages.configSaved'));
      if (ticket === request.current) fetchConfigs(selectedLine);
    } catch (err: unknown) {
      if (err && typeof err === 'object' && 'errorFields' in err) return;
      message.error(tc('messages.operationFailed'));
    } finally {
      setSaving(false);
    }
  };

  const handleReset = () => {
    const ticket = request.current;
    modal.confirm({
      title: t('modal.resetConfigTitle'),
      content: t('modal.resetConfigContent'),
      onOk: async () => {
        try {
          await resetAqlConfigs();
          message.success(t('messages.configReset'));
          if (ticket === request.current) fetchConfigs(selectedLine);
        } catch {
          message.error(tc('messages.operationFailed'));
        }
      },
    });
  };

  return (
    <PageShell
      title={t('pageTitle.aqlConfig')}
      actions={
        <Select
          placeholder={t('placeholder.productLineWithGlobal')}
          allowClear
          style={{ width: 200 }}
          value={selectedLine}
          disabled={saving}
          onChange={(v) => setProductLine(v || undefined)}
        >
          {lines.map((code) => <Select.Option key={code} value={code}>{code}</Select.Option>)}
        </Select>
      }
    >
      <DataCard title="">
        {loading ? (
          <div style={{ textAlign: 'center', padding: 48 }}><Spin size="large" /></div>
        ) : (
          <Form form={form} layout="vertical">
            <Row gutter={16}>
              {configs.map((c) => (
                <Col xs={24} lg={8} key={c.config_key}>
                  <Form.Item
                    name={c.config_key}
                    label={
                      <span>
                        {c.config_key}
                        {c.description && <span style={{ color: '#999', fontSize: 12, marginLeft: 4 }}>({c.description})</span>}
                      </span>
                    }
                  >
                    <Input disabled={!c.is_editable} />
                  </Form.Item>
                </Col>
              ))}
            </Row>
            <Space style={{ marginTop: 16 }}>
              <Button type="primary" icon={<SaveOutlined />} disabled={!canSave || !configs.length} loading={saving} onClick={handleSave}>
                {tc('actions.save')}
              </Button>
              {globalAdmin && !selectedLine && <Button icon={<RestOutlined />} onClick={handleReset}>
                {t('actions.resetConfig')}
              </Button>}
            </Space>
          </Form>
        )}
      </DataCard>
    </PageShell>
  );
}
