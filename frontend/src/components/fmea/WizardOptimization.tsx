import { CheckCircleOutlined } from '@ant-design/icons';
import { Card, Col, DatePicker, Input, InputNumber, message, Result, Row, Select, Space, Tag, Typography } from 'antd';
import dayjs from 'dayjs';
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import type { GraphEdge, GraphNode } from '../../types';
import { calculateAP, calculateRevisedAP, hasFmeaActionVerification } from '../../utils/fmea';
import { buildRows, getPfmeaRowSeverity, getProcessChain, getRowSeverity } from '../../utils/fmeaTable';

type Priority = 'H' | 'M' | 'L';

interface WizardOptimizationProps {
  kind: 'dfmea' | 'pfmea';
  nodes: GraphNode[];
  edges: GraphEdge[];
  onChange: (nodes: GraphNode[], edges: GraphEdge[]) => void;
  suggestMeasure?: (mode: string, ap: Priority) => string;
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div>
      <div style={{ marginBottom: 4 }}>{label}</div>
      {children}
    </div>
  );
}

const priorityColors = { H: 'red', M: 'orange', L: 'green' };
const dateValue = (value?: string) => value ? dayjs(value) : undefined;

export default function WizardOptimization({ kind, nodes, edges, onChange, suggestMeasure }: WizardOptimizationProps) {
  const { t: translate } = useTranslation(kind);
  const t = (key: string) => translate(`wizard.optimization.${key}`);
  const nodeMap = new Map(nodes.map(node => [node.id, node]));
  const rows = buildRows(nodes, edges).map(row => {
    const mode = nodeMap.get(row.failureModeNodeId);
    const cause = row.failureCauseNodeId ? nodeMap.get(row.failureCauseNodeId) : undefined;
    const detection = nodeMap.get(row.detectionControlIds[0]);
    const s = kind === 'pfmea' ? getPfmeaRowSeverity(row, nodeMap) : getRowSeverity(row, nodeMap);
    const o = cause?.occurrence ?? 0;
    const d = detection?.detection ?? 0;
    return { row, mode, cause, s, o, d, ap: calculateAP(s, o, d) };
  }).filter(({ row, ap }) => ap === 'H' || ap === 'M' || row.recommendedActionIds.length > 0);

  if (!rows.length) {
    return <Result icon={<CheckCircleOutlined />} title={t('noOptimization')} subTitle={t('noOptimizationHint')} />;
  }

  const statusOptions = ['open', 'in_progress', 'completed', 'not_executed'].map(value => ({
    value, label: t(`statusOptions.${value}`),
  }));

  return (
    <div>
      <Typography.Paragraph>{t('mustOptimize')}</Typography.Paragraph>
      {rows.map(({ row, mode, cause, s, o, d, ap }) => {
        const carrier = cause ?? mode;
        const action = nodeMap.get(row.recommendedActionIds[0]);
        const revisedAP = calculateRevisedAP(s, action);
        const verified = action?.status === 'completed' && hasFmeaActionVerification(s, action);
        const disposition = ap === 'H' ? 'control_sufficiency_reason' : 'risk_acceptance_reason';
        const dispositionLabel = ap === 'H' ? t('controlSufficiency') : t('riskAcceptance');

        const saveDisposition = (field: 'control_sufficiency_reason' | 'risk_acceptance_reason' | 'management_review_evidence', value: string) => {
          onChange(nodes.map(node => node.id === carrier?.id ? { ...node, [field]: value } : node), edges);
        };
        const saveAction = (changes: Partial<GraphNode>) => {
          if (!carrier) return;
          const next: GraphNode = {
            ...(action ?? {
              id: `w${crypto.randomUUID()}_ra`, type: 'RecommendedAction', name: '', severity: 0, occurrence: 0, detection: 0,
            }),
            ...changes,
          };
          if (next.status === 'completed' && !hasFmeaActionVerification(s, next)) {
            message.warning(t('verificationMissing'));
            if (changes.status === 'completed') return;
            next.status = 'in_progress';
          }
          next.revised_ap = calculateRevisedAP(s, next);
          if (action) {
            onChange(nodes.map(node => node.id === action.id ? next : node), edges);
          } else {
            onChange([...nodes, next], [...edges, { source: carrier.id, target: next.id, type: 'OPTIMIZED_BY' }]);
          }
        };

        return (
          <Card key={row.key} size="small" style={{ marginBottom: 12 }}
            title={<Space wrap align="center">
              <Tag color={ap ? priorityColors[ap] : undefined}>AP {ap || '–'}</Tag>
              <span>{getProcessChain(row.functionNodeId, nodeMap, edges)}</span>
              <span>{mode?.name}</span>
              <span>{cause?.name}</span>
              <span style={{ color: 'var(--qf-text-tertiary)', fontSize: 12 }}>S{s} O{o} D{d}</span>
            </Space>}>
            <Row gutter={[12, 8]}>
              {carrier && (
                <Col span={24}>
                  <Field label={dispositionLabel}>
                    <Input.TextArea aria-label={dispositionLabel} value={carrier[disposition] ?? ''}
                      onChange={event => saveDisposition(disposition, event.target.value)} />
                  </Field>
                </Col>
              )}
              {s >= 9 && (ap === 'H' || ap === 'M') && carrier && (
                <Col span={24}>
                  <Field label={t('managementReview')}>
                    <Input.TextArea aria-label={t('managementReview')} value={carrier.management_review_evidence ?? ''}
                      onChange={event => saveDisposition('management_review_evidence', event.target.value)} />
                  </Field>
                </Col>
              )}
              <Col span={24}>
                <Field label={t('measure')}>
                  <Input.TextArea rows={2} aria-label={t('measure')}
                    placeholder={(ap && suggestMeasure?.(mode?.name ?? '', ap)) || t('measurePlaceholder')}
                    value={action?.name ?? ''} onChange={event => saveAction({ name: event.target.value })} />
                </Field>
              </Col>
              <Col xs={24} sm={8}>
                <Field label={t('responsible')}>
                  <Input size="small" aria-label={t('responsible')} placeholder={t('responsiblePlaceholder')}
                    value={action?.responsible ?? ''} onChange={event => saveAction({ responsible: event.target.value })} />
                </Field>
              </Col>
              <Col xs={24} sm={8}>
                <Field label={t('dueDate')}>
                  <DatePicker size="small" style={{ width: '100%' }} placeholder={t('dueDate')}
                    value={dateValue(action?.due_date)} onChange={value => saveAction({ due_date: value?.format('YYYY-MM-DD') ?? '' })} />
                </Field>
              </Col>
              <Col xs={24} sm={8}>
                <Field label={t('status')}>
                  <Select size="small" style={{ width: '100%' }} options={statusOptions} allowClear aria-label={t('status')}
                    value={action?.status} onChange={value => saveAction({ status: value })} />
                </Field>
              </Col>
              <Col span={24}>
                <Field label={t('actionTaken')}>
                  <Input.TextArea rows={2} aria-label={t('actionTaken')} placeholder={t('actionTakenPlaceholder')}
                    value={action?.action_taken ?? ''} onChange={event => saveAction({ action_taken: event.target.value })} />
                </Field>
              </Col>
              <Col span={24}>
                <Field label={t('verificationEvidence')}>
                  <Input.TextArea aria-label={t('verificationEvidence')} value={action?.verification_evidence ?? ''}
                    onChange={event => saveAction({ verification_evidence: event.target.value })} />
                </Field>
              </Col>
              <Col xs={24} sm={8}>
                <Field label={t('completionDate')}>
                  <DatePicker size="small" style={{ width: '100%' }} placeholder={t('completionDate')}
                    value={dateValue(action?.completion_date)}
                    onChange={value => saveAction({ completion_date: value?.format('YYYY-MM-DD') ?? '' })} />
                </Field>
              </Col>
              <Col xs={24} sm={16}>
                <Field label={t('revisedRatings')}>
                  <Space wrap>
                    <span>S'</span>
                    <InputNumber aria-label="S′" size="small" min={1} max={10} style={{ width: 56 }}
                      value={action?.revised_severity || undefined} onChange={value => saveAction({ revised_severity: value ?? 0 })} />
                    <span>O'</span>
                    <InputNumber aria-label="O′" size="small" min={1} max={10} style={{ width: 56 }}
                      value={action?.revised_occurrence || undefined} onChange={value => saveAction({ revised_occurrence: value ?? 0 })} />
                    <span>D'</span>
                    <InputNumber aria-label="D′" size="small" min={1} max={10} style={{ width: 56 }}
                      value={action?.revised_detection || undefined} onChange={value => saveAction({ revised_detection: value ?? 0 })} />
                    <span>{t('revisedAp')}</span>
                    <Tag color={revisedAP ? priorityColors[revisedAP] : undefined}>{revisedAP || '-'}</Tag>
                    {revisedAP && !verified && <Tag>{t('pendingVerification')}</Tag>}
                  </Space>
                </Field>
              </Col>
            </Row>
          </Card>
        );
      })}
    </div>
  );
}
