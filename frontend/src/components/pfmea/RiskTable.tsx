import { useState, type CSSProperties } from 'react';
import { useTranslation } from 'react-i18next';
import { Input, InputNumber, Popover, Select, Table, Tag, Tooltip } from 'antd';
import type { GraphNode, GraphEdge, PfmeaEffectStatus } from '../../types';
import { buildRows, getPfmeaEffectSeverity, getPfmeaRowSeverity, getRowEffectNodes, pfmeaEffectAudiences, type FMEARow } from '../../utils/fmeaTable';
import { calculateAP } from '../../utils/fmea';

interface RiskTableProps {
  nodes: GraphNode[];
  edges: GraphEdge[];
  fmeaId: string;
  onChange: (nodes: GraphNode[], edges: GraphEdge[]) => void;
}

const assessmentStatuses: PfmeaEffectStatus[] = ['assessed', 'pending_verification', 'no_impact', 'not_applicable'];

/**
 * Dark-theme badge style for a CC/SC special-characteristic tag.
 * Uses the palette accent colors (#ff4757 / #ffb800) at low alpha so the badge
 * reads as a glow on the dark table instead of the light-theme pale tints.
 */
export function specialCharBadgeStyle(tag: 'CC' | 'SC' | string): CSSProperties {
  if (tag === 'CC') {
    return { background: 'rgba(255, 71, 87, 0.15)', color: '#ff4757', border: '1px solid rgba(255, 71, 87, 0.4)' };
  }
  if (tag === 'SC') {
    return { background: 'rgba(255, 184, 0, 0.15)', color: '#ffb800', border: '1px solid rgba(255, 184, 0, 0.4)' };
  }
  return {};
}

/** CC wins; else list SC WEF names (collapse to SC×N when >2); '-' when none. */
export function aggregateSpecialCharacteristic(
  stepFunc: GraphNode | undefined,
  weFunctionNodes: GraphNode[],
  edges: GraphEdge[],
): { label: string; tag: 'CC' | 'SC' | '-'; hasStructuredCharacteristics: boolean } {
  const classifications = (node: GraphNode | undefined) => {
    if (Array.isArray(node?.characteristics)) {
      return {
        structured: true,
        values: node.characteristics
          .map((characteristic) => characteristic.classification)
          .filter((classification): classification is 'CC' | 'SC' => classification === 'CC' || classification === 'SC'),
      };
    }
    return {
      structured: false,
      values: node?.classification === 'CC' || node?.classification === 'SC' ? [node.classification] : [],
    };
  };

  const stepClasses = classifications(stepFunc);
  const linkedWefs = weFunctionNodes.filter((wef) =>
    edges.some((edge) => edge.source === stepFunc?.id && edge.target === wef.id && edge.type === 'FUNCTION_MAPPED_TO'),
  );
  const wefClasses = linkedWefs.map((wef) => ({ wef, ...classifications(wef) }));
  const hasStructuredCharacteristics = stepClasses.structured || wefClasses.some(({ structured }) => structured);

  if (stepClasses.values.includes('CC') || wefClasses.some(({ values }) => values.includes('CC'))) return { label: 'CC', tag: 'CC', hasStructuredCharacteristics };
  const scWefs = [
    ...(stepFunc && stepClasses.values.includes('SC') ? [stepFunc] : []),
    ...wefClasses.filter(({ values }) => values.includes('SC')).map(({ wef }) => wef),
  ];
  if (scWefs.length === 0) return { label: '-', tag: '-', hasStructuredCharacteristics };
  if (scWefs.length <= 2) return { label: `SC(${scWefs.map((wef) => wef.name).join('/')})`, tag: 'SC', hasStructuredCharacteristics };
  return { label: `SC×${scWefs.length}`, tag: 'SC', hasStructuredCharacteristics };
}

export default function RiskTable({ nodes, edges, fmeaId, onChange }: RiskTableProps) {
  const { t } = useTranslation('pfmea');
  void fmeaId;
  const nodeMap = new Map(nodes.map((n) => [n.id, n]));
  const rows = buildRows(nodes, edges);

  const updateNode = (id: string, patch: Partial<GraphNode>) =>
    onChange(nodes.map((n) => (n.id === id ? { ...n, ...patch } : n)), edges);
  const updateEffect = (effect: GraphNode, changes: Partial<GraphNode>) => {
    const updated = { ...effect, ...changes };
    updateNode(effect.id, { ...changes, severity: getPfmeaEffectSeverity(updated) ?? 0 });
  };
  const audienceLabels = {
    plant: t('wizard.risk.severityPlant'),
    customer: t('wizard.risk.severityCustomer'),
    user: t('wizard.risk.severityUser'),
  };
  const statusOptions = assessmentStatuses.map(value => ({ value, label: t(`wizard.risk.assessment.${value}`) }));

  const getScores = (row: FMEARow) => {
    const s = getPfmeaRowSeverity(row, nodeMap);
    const o = row.failureCauseNodeId ? nodeMap.get(row.failureCauseNodeId)?.occurrence ?? 0 : 0;
    const d = nodeMap.get(row.detectionControlIds[0])?.detection ?? 0;
    return { s, o, d, ap: calculateAP(s, o, d) };
  };

  const columns = [
    {
      title: t('wizard.failure.failureEffect'), dataIndex: 'effect', key: 'effect',
      render: (_: unknown, row: FMEARow) => row.failureEffectNodeIds.map((id) => nodeMap.get(id)?.name).join(' / '),
    },
    {
      title: 'S', key: 'severity', width: 90,
      render: (_: unknown, row: FMEARow) => {
        const effects = getRowEffectNodes(row, nodeMap);
        const content = (
          <div style={{ display: 'grid', gap: 4 }}>
            {effects.map(effect => (
              <div key={effect.id}>
                {effects.length > 1 && <strong>{effect.name}</strong>}
                {pfmeaEffectAudiences.map(audience => {
                  const assessment = effect.effect_assessments?.[audience];
                  const status = assessment?.status ?? 'assessed';
                  const rating = `severity_${audience}` as const;
                  const label = audienceLabels[audience];
                  return (
                    <div key={audience} style={{ display: 'grid', gap: 4, marginTop: 8 }}>
                      <label>{label}{status === 'assessed' && (
                        <InputNumber min={1} max={10} value={effect[rating] || undefined}
                          onChange={value => updateEffect(effect, { [rating]: value ?? 0 })} />
                      )}</label>
                      <Select<PfmeaEffectStatus> aria-label={t('wizard.risk.assessmentLabel', { audience: label })}
                        size="small" value={status} options={statusOptions}
                        getPopupContainer={trigger => trigger.parentElement!}
                        onChange={value => updateEffect(effect, {
                          [rating]: undefined,
                          effect_assessments: { ...effect.effect_assessments, [audience]: { status: value } },
                        })} />
                      {(status === 'no_impact' || status === 'not_applicable') && (
                        <Input aria-label={t('wizard.risk.assessmentEvidence', { audience: label })}
                          placeholder={t('wizard.risk.assessmentEvidence', { audience: label })} value={assessment?.evidence ?? ''}
                          onChange={event => updateEffect(effect, {
                            effect_assessments: {
                              ...effect.effect_assessments, [audience]: { ...assessment, status, evidence: event.target.value },
                            },
                          })} />
                      )}
                    </div>
                  );
                })}
              </div>
            ))}
          </div>
        );
        return <SeverityCell severity={getPfmeaRowSeverity(row, nodeMap)} title={t('wizard.risk.severityDialog')} content={content} />;
      },
    },
    { title: t('wizard.failure.failureMode'), key: 'fm', render: (_: unknown, row: FMEARow) => nodeMap.get(row.failureModeNodeId)?.name },
    { title: t('wizard.failure.failureCause'), key: 'fc', render: (_: unknown, row: FMEARow) => row.failureCauseNodeId ? nodeMap.get(row.failureCauseNodeId)?.name : '' },
    { title: t('wizard.failure.preventionControl'), key: 'pc', render: (_: unknown, row: FMEARow) => row.preventionControlIds[0] ? nodeMap.get(row.preventionControlIds[0])?.name : '' },
    {
      title: 'O', key: 'o', width: 70,
      render: (_: unknown, row: FMEARow) => {
        const pcName = row.preventionControlIds[0] ? nodeMap.get(row.preventionControlIds[0])?.name ?? '' : '';
        const disabled = !pcName.trim();
        return <InputNumber min={0} max={10} disabled={disabled} value={row.failureCauseNodeId ? nodeMap.get(row.failureCauseNodeId)?.occurrence ?? 0 : 0}
          onChange={(v) => updateNode(row.failureCauseNodeId!, { occurrence: v ?? 0 })} style={{ width: 60 }} />;
      },
    },
    { title: t('wizard.failure.detectionControl'), key: 'dc', render: (_: unknown, row: FMEARow) => row.detectionControlIds[0] ? nodeMap.get(row.detectionControlIds[0])?.name : '' },
    {
      title: 'D', key: 'd', width: 70,
      render: (_: unknown, row: FMEARow) => {
        const dcId = row.detectionControlIds[0];
        const dcName = dcId ? nodeMap.get(dcId)?.name ?? '' : '';
        const disabled = !dcName.trim();
        return <InputNumber min={0} max={10} disabled={disabled} value={dcId ? nodeMap.get(dcId)?.detection ?? 0 : 0}
          onChange={(v) => updateNode(dcId!, { detection: v ?? 0 })} style={{ width: 60 }} />;
      },
    },
    {
      title: t('wizard.risk.ap'), key: 'ap', width: 60,
      render: (_: unknown, row: FMEARow) => {
        const { ap } = getScores(row);
        const color = ap === 'H' ? 'red' : ap === 'M' ? 'orange' : 'default';
        return ap ? <Tag color={color}>{ap}</Tag> : '';
      },
    },
    {
      title: 'RPN', key: 'rpn', width: 70,
      render: (_: unknown, row: FMEARow) => {
        const { s, o, d, ap } = getScores(row);
        return ap ? s * o * d : '';
      },
    },
    {
      title: t('wizard.risk.class'), key: 'class', width: 90,
      render: (_: unknown, row: FMEARow) => {
        const stepFunc = nodeMap.get(row.functionNodeId);
        const wefs = nodes.filter((n) => n.type === 'ProcessWorkElementFunction');
        const { label, tag } = aggregateSpecialCharacteristic(stepFunc, wefs, edges);
        return <Tooltip title={label}><Tag style={specialCharBadgeStyle(tag)}>{label}</Tag></Tooltip>;
      },
    },
  ];

  return <Table rowKey="key" dataSource={rows} columns={columns as any} pagination={false} size="small" bordered />;
}

function SeverityCell({ severity, title, content }: {
  severity: number;
  title: React.ReactNode;
  content: React.ReactNode;
}) {
  const [open, setOpen] = useState(false);
  return (
    <Popover
      content={content}
      title={title}
      trigger="click"
      open={open}
      onOpenChange={setOpen}
    >
      <ButtonLike value={severity} />
    </Popover>
  );
}

function ButtonLike({ value, ...rest }: { value: number } & React.HTMLAttributes<HTMLAnchorElement>) {
  return (
    <a
      role="button"
      tabIndex={0}
      aria-label={typeof value === 'number' && value > 0 ? `severity ${value}` : 'severity unrated'}
      {...rest}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          e.currentTarget.click();
        }
      }}
    >
      {value || '-'}
    </a>
  );
}
