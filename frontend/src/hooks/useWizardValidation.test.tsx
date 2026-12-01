import { describe, it, expect } from 'vitest';
import { renderHook } from '@testing-library/react';
import { useWizardValidation } from './useWizardValidation';
import type { GraphNode, GraphEdge } from '../types';

const n = (id: string, type: string, props: Partial<GraphNode> = {}): GraphNode => ({
  id, type, name: id, severity: 0, occurrence: 0, detection: 0, ...props,
});
const e = (source: string, target: string, type: string): GraphEdge => ({ source, target, type });

const MAP: Record<string, string> = { "Interface matrix": "Interface", "P-diagram/parameter diagram": "DesignParameter" };
const NO_TOOLS: string[] = [];
const NO_MAP: Record<string, string> = {};

describe('useWizardValidation — Step 5 cause-less vs unrated', () => {
  it('reports missing cause (not unrated S/O/D) for a cause-less row', () => {
    const nodes = [n('func1', 'ProcessWorkElementFunction'), n('fm1', 'FailureMode')];
    const edges = [e('func1', 'fm1', 'HAS_FAILURE_MODE')];
    const { result } = renderHook(() => useWizardValidation(nodes, edges, NO_TOOLS, NO_MAP));
    expect(result.current.step5MissingCause).toBe(true);
    expect(result.current.step5Unrated).toBe(false);
    expect(result.current.step5Complete).toBe(false);
    expect(result.current.warnings).toContain(4);
  });

  it('reports unrated S/O/D when a cause exists but a rating is still zero', () => {
    const nodes = [
      n('func1', 'ProcessWorkElementFunction'),
      n('fm1', 'FailureMode'),
      n('fc1', 'FailureCause', { occurrence: 5 }),
      n('fe1', 'FailureEffect', { severity: 0 }),
    ];
    const edges = [e('func1', 'fm1', 'HAS_FAILURE_MODE'), e('fc1', 'fm1', 'CAUSE_OF'), e('fm1', 'fe1', 'EFFECT_OF')];
    const { result } = renderHook(() => useWizardValidation(nodes, edges, NO_TOOLS, NO_MAP));
    expect(result.current.step5MissingCause).toBe(false);
    expect(result.current.step5Unrated).toBe(true);
    expect(result.current.step5Complete).toBe(false);
  });

  it('is complete when every caused row has S/O/D > 0 and PC/DC filled', () => {
    const nodes = [
      n('func1', 'ProcessWorkElementFunction'),
      n('fm1', 'FailureMode'),
      n('fc1', 'FailureCause', { occurrence: 5 }),
      n('fe1', 'FailureEffect', { severity: 7 }),
      n('pc1', 'PreventionControl'),
      n('dc1', 'DetectionControl', { detection: 3 }),
    ];
    const edges = [
      e('func1', 'fm1', 'HAS_FAILURE_MODE'),
      e('fc1', 'fm1', 'CAUSE_OF'),
      e('fm1', 'fe1', 'EFFECT_OF'),
      e('fc1', 'pc1', 'PREVENTED_BY'),
      e('fc1', 'dc1', 'DETECTED_BY'),
    ];
    const { result } = renderHook(() => useWizardValidation(nodes, edges, NO_TOOLS, NO_MAP));
    expect(result.current.step5MissingCause).toBe(false);
    expect(result.current.step5Unrated).toBe(false);
    expect(result.current.step5Complete).toBe(true);
    expect(result.current.warnings).not.toContain(4);
  });
});

describe('useWizardValidation — multi-effect S=max', () => {
  it('rates a row complete when the max effect severity > 0 even if another effect is 0', () => {
    const nodes = [
      n('func1', 'ProcessWorkElementFunction'),
      n('fm1', 'FailureMode'),
      n('fc1', 'FailureCause', { occurrence: 5 }),
      n('fe1', 'FailureEffect', { severity: 0 }),
      n('fe2', 'FailureEffect', { severity: 7 }),
      n('pc1', 'PreventionControl'),
      n('dc1', 'DetectionControl', { detection: 3 }),
    ];
    const edges = [
      e('func1', 'fm1', 'HAS_FAILURE_MODE'),
      e('fc1', 'fm1', 'CAUSE_OF'),
      e('fm1', 'fe1', 'EFFECT_OF'),
      e('fm1', 'fe2', 'EFFECT_OF'),
      e('fc1', 'pc1', 'PREVENTED_BY'),
      e('fc1', 'dc1', 'DETECTED_BY'),
    ];
    const { result } = renderHook(() => useWizardValidation(nodes, edges, NO_TOOLS, NO_MAP));
    expect(result.current.step5MissingCause).toBe(false);
    expect(result.current.step5Unrated).toBe(false);
    expect(result.current.step5Complete).toBe(true);
  });

  it('rates a row unrated when every effect severity is 0', () => {
    const nodes = [
      n('func1', 'ProcessWorkElementFunction'),
      n('fm1', 'FailureMode'),
      n('fc1', 'FailureCause', { occurrence: 5 }),
      n('fe1', 'FailureEffect', { severity: 0 }),
      n('fe2', 'FailureEffect', { severity: 0 }),
      n('dc1', 'DetectionControl', { detection: 3 }),
    ];
    const edges = [
      e('func1', 'fm1', 'HAS_FAILURE_MODE'),
      e('fc1', 'fm1', 'CAUSE_OF'),
      e('fm1', 'fe1', 'EFFECT_OF'),
      e('fm1', 'fe2', 'EFFECT_OF'),
      e('fc1', 'dc1', 'DETECTED_BY'),
    ];
    const { result } = renderHook(() => useWizardValidation(nodes, edges, NO_TOOLS, NO_MAP));
    expect(result.current.step5MissingCause).toBe(false);
    expect(result.current.step5Unrated).toBe(true);
    expect(result.current.step5Complete).toBe(false);
  });
});

describe('useWizardValidation — structure gaps from selected tools', () => {
  it('reports a structure gap when a mapped tool has no HAS_PARAMETER-attached node', () => {
    const nodes = [n('comp1', 'Component')];
    const { result } = renderHook(() => useWizardValidation(nodes, [], ['Interface matrix'], MAP));
    expect(result.current.structureGaps).toEqual([{ tool: 'Interface matrix', nodeType: 'Interface' }]);
  });

  it('reports no gap when the required node is attached via HAS_PARAMETER', () => {
    const nodes = [n('comp1', 'Component'), n('iface1', 'Interface')];
    const edges = [e('comp1', 'iface1', 'HAS_PARAMETER')];
    const { result } = renderHook(() => useWizardValidation(nodes, edges, ['Interface matrix'], MAP));
    expect(result.current.structureGaps).toEqual([]);
  });

  it('reports no gap when no structure-class tools are selected', () => {
    const nodes = [n('comp1', 'Component')];
    const { result } = renderHook(() => useWizardValidation(nodes, [], ['Function analysis'], MAP));
    expect(result.current.structureGaps).toEqual([]);
  });

  it('does NOT put structure gaps into warnings (gaps stay separate, never block)', () => {
    const nodes = [n('sys1', 'System')];
    const { result } = renderHook(() => useWizardValidation(nodes, [], ['Interface matrix'], MAP));
    expect(result.current.structureGaps.length).toBe(1);
    // structureGaps is a separate field; gaps must never leak into warnings.
    // canFinish in DFMEAWizardPage = warnings.length===0 && step3/4/5 complete,
    // so as long as gaps aren't in warnings, they cannot block finish.
    expect(result.current.warnings).toEqual([]);
  });
});

describe('useWizardValidation — Step 6 optimization completed-action gate', () => {
  // Defect B (02.6/02.13): a RecommendedAction with status=completed must carry
  // the 5 completion fields (action_taken / completion_date / revised_occurrence /
  // revised_detection / revised_ap). step6Complete blocks finish otherwise.
  const rowWithAction = (raProps: Partial<GraphNode>) => ({
    nodes: [
      n('func1', 'ProcessWorkElementFunction'),
      n('fm1', 'FailureMode'),
      n('fc1', 'FailureCause', { occurrence: 5 }),
      n('fe1', 'FailureEffect', { severity: 7 }),
      n('pc1', 'PreventionControl'),
      n('dc1', 'DetectionControl', { detection: 3 }),
      n('ra1', 'RecommendedAction', raProps),
    ],
    edges: [
      e('func1', 'fm1', 'HAS_FAILURE_MODE'),
      e('fc1', 'fm1', 'CAUSE_OF'),
      e('fm1', 'fe1', 'EFFECT_OF'),
      e('fc1', 'pc1', 'PREVENTED_BY'),
      e('fc1', 'dc1', 'DETECTED_BY'),
      e('fc1', 'ra1', 'OPTIMIZED_BY'),
    ],
  });

  it('blocks finish when a completed action is missing completion fields', () => {
    const g = rowWithAction({ status: 'completed', responsible: 'Engineer Zhang', due_date: '2026-08-31' });
    const { result } = renderHook(() => useWizardValidation(g.nodes, g.edges, NO_TOOLS, NO_MAP));
    expect(result.current.step6MissingCompletedFields).toBe(true);
    expect(result.current.step6Complete).toBe(false);
    expect(result.current.warnings).toContain(5);
  });

  it('allows finish when a completed action has all 5 completion fields', () => {
    const g = rowWithAction({
      status: 'completed', responsible: 'Engineer Zhang', due_date: '2026-08-31',
      action_taken: 'AOI re-inspection station added', completion_date: '2026-08-15',
      revised_occurrence: 3, revised_detection: 2, revised_ap: 'L',
    });
    const { result } = renderHook(() => useWizardValidation(g.nodes, g.edges, NO_TOOLS, NO_MAP));
    expect(result.current.step6MissingCompletedFields).toBe(false);
    expect(result.current.step6Complete).toBe(true);
    expect(result.current.warnings).not.toContain(5);
  });

  it('ignores non-completed actions (open needs no completion fields)', () => {
    const g = rowWithAction({ status: 'open', responsible: 'Engineer Zhang', due_date: '2026-08-31' });
    const { result } = renderHook(() => useWizardValidation(g.nodes, g.edges, NO_TOOLS, NO_MAP));
    expect(result.current.step6Complete).toBe(true);
  });
});

describe('useWizardValidation — Step 6 optimization not_executed reason gate', () => {
  // Defect C (02.6/02.13): a not_executed RecommendedAction requires a
  // risk-disposition reason on the row's FailureCause (control_sufficiency_reason
  // / risk_acceptance_reason), or the FailureMode for placeholder rows.
  const rowWithAction = (fcProps: Partial<GraphNode>) => ({
    nodes: [
      n('func1', 'ProcessWorkElementFunction'),
      n('fm1', 'FailureMode'),
      n('fc1', 'FailureCause', { occurrence: 5, ...fcProps }),
      n('fe1', 'FailureEffect', { severity: 7 }),
      n('pc1', 'PreventionControl'),
      n('dc1', 'DetectionControl', { detection: 3 }),
      n('ra1', 'RecommendedAction', { status: 'not_executed' }),
    ],
    edges: [
      e('func1', 'fm1', 'HAS_FAILURE_MODE'),
      e('fc1', 'fm1', 'CAUSE_OF'),
      e('fm1', 'fe1', 'EFFECT_OF'),
      e('fc1', 'pc1', 'PREVENTED_BY'),
      e('fc1', 'dc1', 'DETECTED_BY'),
      e('fc1', 'ra1', 'OPTIMIZED_BY'),
    ],
  });

  it('blocks finish when a not_executed action has no disposition reason', () => {
    const g = rowWithAction({});
    const { result } = renderHook(() => useWizardValidation(g.nodes, g.edges, NO_TOOLS, NO_MAP));
    expect(result.current.step6MissingNotExecutedReason).toBe(true);
    expect(result.current.step6Complete).toBe(false);
    expect(result.current.warnings).toContain(5);
  });

  it('allows finish when the cause carries control_sufficiency_reason', () => {
    const g = rowWithAction({ control_sufficiency_reason: 'Existing PC already covers H-level risk' });
    const { result } = renderHook(() => useWizardValidation(g.nodes, g.edges, NO_TOOLS, NO_MAP));
    expect(result.current.step6MissingNotExecutedReason).toBe(false);
    expect(result.current.step6Complete).toBe(true);
    expect(result.current.warnings).not.toContain(5);
  });

  it('allows finish when the cause carries risk_acceptance_reason', () => {
    const g = rowWithAction({ risk_acceptance_reason: 'Risk acceptable' });
    const { result } = renderHook(() => useWizardValidation(g.nodes, g.edges, NO_TOOLS, NO_MAP));
    expect(result.current.step6Complete).toBe(true);
  });
});

describe('useWizardValidation — Step 6 optimization S=9-10 management-review gate', () => {
  // Defect D (02.6/02.13): an S=9-10 + AP=H/M row requires management_review_evidence
  // on its FailureCause (or FailureMode fallback). S = max effect severity, AP = lookup.
  const highRow = (fcProps: Partial<GraphNode>) => ({
    nodes: [
      n('func1', 'ProcessWorkElementFunction'),
      n('fm1', 'FailureMode'),
      n('fc1', 'FailureCause', { occurrence: 5, ...fcProps }),
      n('fe1', 'FailureEffect', { severity: 9 }), // S=9
      n('pc1', 'PreventionControl'),
      n('dc1', 'DetectionControl', { detection: 5 }), // O=5,D=5 → AP=H
    ],
    edges: [
      e('func1', 'fm1', 'HAS_FAILURE_MODE'),
      e('fc1', 'fm1', 'CAUSE_OF'),
      e('fm1', 'fe1', 'EFFECT_OF'),
      e('fc1', 'pc1', 'PREVENTED_BY'),
      e('fc1', 'dc1', 'DETECTED_BY'),
    ],
  });

  it('blocks finish when an S=9 AP=H row has no management_review_evidence', () => {
    const g = highRow({});
    const { result } = renderHook(() => useWizardValidation(g.nodes, g.edges, NO_TOOLS, NO_MAP));
    expect(result.current.step6MissingMgmtReview).toBe(true);
    expect(result.current.step6Complete).toBe(false);
  });

  it('allows finish when the cause carries management_review_evidence', () => {
    const g = highRow({ management_review_evidence: 'Management review minutes 2026-07-27' });
    const { result } = renderHook(() => useWizardValidation(g.nodes, g.edges, NO_TOOLS, NO_MAP));
    expect(result.current.step6MissingMgmtReview).toBe(false);
    expect(result.current.step6Complete).toBe(true);
  });

  it('does not require evidence for low-severity rows (S<9)', () => {
    const g = highRow({});
    g.nodes[3] = n('fe1', 'FailureEffect', { severity: 7 }); // S=7 < 9
    const { result } = renderHook(() => useWizardValidation(g.nodes, g.edges, NO_TOOLS, NO_MAP));
    expect(result.current.step6MissingMgmtReview).toBe(false);
  });
});

describe('useWizardValidation — failure-chain name completeness (Step 4)', () => {
  // The wizard creates FM/FE/FC with empty names by default (so the AI
  // SmartSuggestionDropdown doesn't auto-fire on a placeholder). step4Complete
  // must therefore check non-empty NAMES, not just that a HAS_FAILURE_MODE
  // edge exists — otherwise a user can finish a DFMEA with blank failure fields.
  const chain = (fmName: string, feName: string, fcName: string) => ({
    nodes: [
      n('func1', 'ProcessWorkElementFunction'),
      n('fm1', 'FailureMode', { name: fmName }),
      n('fe1', 'FailureEffect', { name: feName, severity: 7 }),
      n('fc1', 'FailureCause', { name: fcName, occurrence: 5 }),
      n('dc1', 'DetectionControl', { name: 'Detection', detection: 3 }),
    ],
    edges: [
      e('func1', 'fm1', 'HAS_FAILURE_MODE'),
      e('fm1', 'fe1', 'EFFECT_OF'),
      e('fc1', 'fm1', 'CAUSE_OF'),
      e('fc1', 'dc1', 'DETECTED_BY'),
    ],
  });

  it('blocks completion when a FailureMode name is empty', () => {
    const c = chain('', 'Effect', 'Cause');
    const { result } = renderHook(() => useWizardValidation(c.nodes, c.edges, NO_TOOLS, NO_MAP));
    expect(result.current.step4Complete).toBe(false);
    expect(result.current.warnings).toContain(3);
  });

  it('blocks completion when a FailureEffect name is empty', () => {
    const c = chain('Mode', '', 'Cause');
    const { result } = renderHook(() => useWizardValidation(c.nodes, c.edges, NO_TOOLS, NO_MAP));
    expect(result.current.step4Complete).toBe(false);
    expect(result.current.warnings).toContain(3);
  });

  it('blocks completion when a FailureCause name is empty', () => {
    const c = chain('Mode', 'Effect', '');
    const { result } = renderHook(() => useWizardValidation(c.nodes, c.edges, NO_TOOLS, NO_MAP));
    expect(result.current.step4Complete).toBe(false);
    expect(result.current.warnings).toContain(3);
  });

  it('completes Step 4 when FM/FE/FC are all named', () => {
    const c = chain('Mode', 'Effect', 'Cause');
    const { result } = renderHook(() => useWizardValidation(c.nodes, c.edges, NO_TOOLS, NO_MAP));
    expect(result.current.step4Complete).toBe(true);
    expect(result.current.warnings).not.toContain(3);
  });
});
