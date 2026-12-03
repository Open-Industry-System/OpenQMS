import { useTranslation } from 'react-i18next';
import { Card, Input, Select, Button, Empty, Space, Modal } from 'antd';
import { PlusOutlined } from '@ant-design/icons';
import type { Characteristic, GraphNode, GraphEdge } from '../../types';
import CharacteristicEditor from '../fmea/CharacteristicEditor';
import {
  characteristicKindForFunction,
  cleanupCharacteristicReferences,
  findCharacteristicReferenceImpacts,
  getSameStepProductCharacteristicOptions,
  updateFunctionCharacteristics,
} from '../../utils/fmeaCharacteristics';

interface FunctionTreeEditorProps {
  nodes: GraphNode[];
  edges: GraphEdge[];
  fmeaId: string;
  onChange: (nodes: GraphNode[], edges: GraphEdge[]) => void;
}

const Z = { severity: 0, occurrence: 0, detection: 0 };
const newId = (p: string) => `w${crypto.randomUUID()}_${p}`;

export default function FunctionTreeEditor({ nodes, edges, fmeaId, onChange }: FunctionTreeEditorProps) {
  const { t } = useTranslation('pfmea');
  void fmeaId;

  const itemFuncs = nodes.filter((n) => n.type === 'ProcessItemFunction');
  const stepNodes = nodes.filter((n) => n.type === 'ProcessStep');
  const weNodes = nodes.filter((n) => n.type === 'ProcessWorkElement');

  const updateNode = (id: string, patch: Partial<GraphNode>) => {
    onChange(nodes.map((n) => (n.id === id ? { ...n, ...patch } : n)), edges);
  };

  const updateCharacteristics = (functionNode: GraphNode, characteristics: Characteristic[]) => {
    const previous = functionNode.characteristics ?? [];
    const deletedProductIds = previous
      .filter((characteristic) => characteristic.kind === 'product' && !characteristics.some((next) => next.id === characteristic.id))
      .map((characteristic) => characteristic.id);
    const impacts = findCharacteristicReferenceImpacts(nodes, deletedProductIds);
    const applyChange = () => {
      const updated = updateFunctionCharacteristics(nodes, functionNode.id, characteristics);
      onChange(
        deletedProductIds.length > 0 ? cleanupCharacteristicReferences(updated, deletedProductIds) : updated,
        edges,
      );
    };

    if (impacts.length > 0) {
      Modal.confirm({
        title: '删除产品特性会清除关联',
        content: `以下过程特性将失去关联：${impacts.map((impact) => impact.characteristicName).join('、')}。确认继续吗？`,
        okText: '确认删除',
        cancelText: '取消',
        okButtonProps: { danger: true },
        onOk: applyChange,
      });
      return;
    }
    applyChange();
  };

  // Branch-local parent resolution for FUNCTION_MAPPED_TO (spec §5 Step 2 + §8):
  //  - ProcessStepFunction  ← maps FROM the ProcessItemFunction of the ProcessItem
  //                              that owns this ProcessStep (HAS_PROCESS_STEP parent).
  //  - ProcessWorkElementFunction ← maps FROM the ProcessStepFunction of the ProcessStep
  //                              that owns this WorkElement (HAS_WORK_ELEMENT parent).
  //  - ProcessItemFunction   ← no FUNCTION_MAPPED_TO parent (top of the chain).
  // `structureParentId` is the id of the structure node this function is being added under
  // (ProcessItem / ProcessStep / ProcessWorkElement), passed from the add-button.
  const itemFunctionOf = (processItemId: string): GraphNode | undefined =>
    nodes.find((n) => n.type === 'ProcessItemFunction' &&
      edges.some((e) => e.source === processItemId && e.target === n.id && e.type === 'HAS_FUNCTION'));
  const stepFunctionOf = (processStepId: string): GraphNode | undefined =>
    nodes.find((n) => n.type === 'ProcessStepFunction' &&
      edges.some((e) => e.source === processStepId && e.target === n.id && e.type === 'HAS_FUNCTION'));
  const processItemOfStep = (stepId: string): GraphNode | undefined =>
    nodes.find((n) => n.type === 'ProcessItem' &&
      edges.some((e) => e.source === n.id && e.target === stepId && e.type === 'HAS_PROCESS_STEP'));

  const parentFunctionsOf = (fn: GraphNode) => {
    if (fn.type === 'ProcessItemFunction') return [];
    const owner = edges.find(e => e.type === 'HAS_FUNCTION' && e.target === fn.id);
    const relation = fn.type === 'ProcessStepFunction' ? 'HAS_PROCESS_STEP' : 'HAS_WORK_ELEMENT';
    const parent = owner && edges.find(e => e.type === relation && e.target === owner.source);
    const parentType = fn.type === 'ProcessStepFunction' ? 'ProcessItemFunction' : 'ProcessStepFunction';
    return nodes.filter(node => node.type === parentType && edges.some(e =>
      e.type === 'HAS_FUNCTION' && e.source === parent?.source && e.target === node.id,
    ));
  };

  const renderParentFunction = (fn: GraphNode) => {
    const parents = parentFunctionsOf(fn);
    const active = parents.find(node =>
      edges.some(e => e.type === 'FUNCTION_MAPPED_TO' && e.source === node.id && e.target === fn.id),
    );
    return <Select<string> size="small" style={{ width: '100%' }} allowClear disabled={!parents.length}
      aria-label={t('wizard.function.parentFunction')} placeholder={t('wizard.function.parentFunction')}
      value={active?.id} options={parents.map(node => ({ value: node.id, label: node.name || node.id }))}
      onChange={value => {
        const remaining = edges.filter(e => !(e.type === 'FUNCTION_MAPPED_TO' && e.target === fn.id));
        onChange(nodes, value ? [...remaining, { source: value, target: fn.id, type: 'FUNCTION_MAPPED_TO' }] : remaining);
      }} />;
  };

  const addFunction = (
    structureParentId: string,
    fnType: 'ProcessItemFunction' | 'ProcessStepFunction' | 'ProcessWorkElementFunction',
  ) => {
    let nextNodes = nodes;
    let nextEdges = edges;

    // Helper: find the ProcessItem that owns a ProcessStep
    const owningItemOfStep = (stepId: string): GraphNode | undefined =>
      nextNodes.find((n) => n.type === 'ProcessItem' &&
        nextEdges.some((e) => e.source === n.id && e.target === stepId && e.type === 'HAS_PROCESS_STEP'));
    const itemFunctionOfMutable = (processItemId: string): GraphNode | undefined =>
      nextNodes.find((n) => n.type === 'ProcessItemFunction' &&
        nextEdges.some((e) => e.source === processItemId && e.target === n.id && e.type === 'HAS_FUNCTION'));

    // Safety net: when adding a ProcessStepFunction under a step whose ProcessItem
    // has no ProcessItemFunction yet, auto-create an empty one so the FUNCTION_MAPPED_TO
    // chain is always branch-local and Step 2 validation can complete.
    if (fnType === 'ProcessStepFunction') {
      const item = owningItemOfStep(structureParentId);
      if (item && !itemFunctionOfMutable(item.id)) {
        const autoId = newId('itemFunc');
        const autoFn: GraphNode = { id: autoId, type: 'ProcessItemFunction', name: '', ...Z } as GraphNode;
        nextNodes = [...nextNodes, autoFn];
        nextEdges = [...nextEdges, { source: item.id, target: autoId, type: 'HAS_FUNCTION' }];
      }
    }

    const fid = newId('func');
    const fn: GraphNode = { id: fid, type: fnType, name: '', ...Z } as GraphNode;
    const newEdges: GraphEdge[] = [{ source: structureParentId, target: fid, type: 'HAS_FUNCTION' }];
    if (fnType === 'ProcessStepFunction') {
      // structureParentId is a ProcessStep; find its ProcessItem, then that item's function.
      const item = processItemOfStep(structureParentId);
      const itemFunc = item ? itemFunctionOfMutable(item.id) : undefined;
      if (itemFunc) newEdges.push({ source: itemFunc.id, target: fid, type: 'FUNCTION_MAPPED_TO' });
    } else if (fnType === 'ProcessWorkElementFunction') {
      // structureParentId is a ProcessWorkElement; find its ProcessStep, then that step's function.
      const step = nextNodes.find((n) => n.type === 'ProcessStep' &&
        nextEdges.some((e) => e.source === n.id && e.target === structureParentId && e.type === 'HAS_WORK_ELEMENT'));
      const stepFunc = step ? stepFunctionOf(step.id) : undefined;
      if (stepFunc) newEdges.push({ source: stepFunc.id, target: fid, type: 'FUNCTION_MAPPED_TO' });
    }
    // ProcessItemFunction: no FUNCTION_MAPPED_TO parent (chain root).
    onChange([...nextNodes, fn], [...nextEdges, ...newEdges]);
  };

  const renderFunctionCard = (fn: GraphNode, allowClass: boolean, classOptions: { value: string; label: string }[]) => {
    const characteristicKind = characteristicKindForFunction('PFMEA', fn.id, nodes, edges);
    const hasStructuredCharacteristics = Array.isArray(fn.characteristics);
    return (
    <Card key={fn.id} size="small" style={{ marginBottom: 8 }}
      title={<Input size="small" value={fn.name} placeholder={t('wizard.function.functionDesc')}
        onChange={(e) => updateNode(fn.id, { name: e.target.value })} />}>
      <Space direction="vertical" style={{ width: '100%' }}>
        {fn.type !== 'ProcessItemFunction' && renderParentFunction(fn)}
        {!hasStructuredCharacteristics && fn.type === 'ProcessStepFunction' && (
          <Input size="small" addonBefore={t('wizard.function.specification')} value={fn.specification ?? ''}
            onChange={(e) => updateNode(fn.id, { specification: e.target.value })} placeholder="偏移度 <= 0.05mm" />
        )}
        {!hasStructuredCharacteristics && fn.type === 'ProcessWorkElementFunction' && (
          <Input size="small" addonBefore={t('wizard.function.requirement')} value={fn.requirement ?? ''}
            onChange={(e) => updateNode(fn.id, { requirement: e.target.value })} placeholder="贴装压力 3.0±0.5N" />
        )}
        {!hasStructuredCharacteristics && allowClass && (
          <Select size="small" value={fn.classification || undefined} placeholder={t('wizard.function.specialCharacteristic')}
            onChange={(v) => updateNode(fn.id, { classification: v || '' })} options={classOptions} style={{ width: 120 }} />
        )}
        {characteristicKind && (
          <CharacteristicEditor
            value={fn.characteristics}
            allowedKind={characteristicKind}
            productOptions={characteristicKind === 'process' ? getSameStepProductCharacteristicOptions(nodes, edges, fn.id) : []}
            readOnly={false}
            onChange={(characteristics) => updateCharacteristics(fn, characteristics)}
          />
        )}
      </Space>
    </Card>
    );
  };

  const classOpts = [
    { value: '', label: '-' },
    { value: 'CC', label: 'CC' },
    { value: 'SC', label: 'SC' },
  ];

  return (
    <div>
      {stepNodes.length === 0 && weNodes.length === 0 && itemFuncs.length === 0 && (
        <Empty description={t('wizard.function.description')} />
      )}
      {/* Item functions */}
      {itemFuncs.map((fn) => renderFunctionCard(fn, false, classOpts))}
      {nodes.filter((n) => n.type === 'ProcessItem').map((pi) => (
        <Button key={pi.id} icon={<PlusOutlined />} size="small" onClick={() => addFunction(pi.id, 'ProcessItemFunction')}>
          {t('wizard.function.addItemFunction')} — {pi.name}
        </Button>
      ))}
      {/* Step functions */}
      {nodes.filter((n) => n.type === 'ProcessStepFunction').map((fn) => renderFunctionCard(fn, true, classOpts))}
      {stepNodes.map((ps) => (
        <Button key={ps.id} icon={<PlusOutlined />} size="small" onClick={() => addFunction(ps.id, 'ProcessStepFunction')}>
          {t('wizard.function.addStepFunction')} — {ps.process_number}
        </Button>
      ))}
      {/* Work element functions */}
      {nodes.filter((n) => n.type === 'ProcessWorkElementFunction').map((fn) => renderFunctionCard(fn, true, classOpts))}
      {weNodes.map((we) => (
        <Button key={we.id} icon={<PlusOutlined />} size="small" onClick={() => addFunction(we.id, 'ProcessWorkElementFunction')}>
          {t('wizard.function.addWorkElementFunction')} — {we.name}({we.classification})
        </Button>
      ))}
    </div>
  );
}
