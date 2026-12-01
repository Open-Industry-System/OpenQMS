import { useMemo } from 'react';
import type { GraphNode, GraphEdge } from '../types';
import { buildRows, getRowSeverity } from '../utils/fmeaTable';
import { calculateAP } from '../utils/fmea';
import { structureGapsForTools, type StructureNodeType } from '../utils/wizardToolStructure';

export interface StructureGap {
  tool: string;
  nodeType: StructureNodeType;
}

export interface StepValidation {
  step3Complete: boolean;
  step4Complete: boolean;
  step5Complete: boolean;
  /** Some row has no FailureCause yet (can't be rated for occurrence). */
  step5MissingCause: boolean;
  /** Some row that has a cause is still missing S/O/D ratings. */
  step5Unrated: boolean;
  /** Some row's cause has an empty Prevention or Detection control name. */
  step5MissingControl: boolean;
  /** Step 6 (optimization): a completed RecommendedAction is missing one of the
   *  5 completion fields (action_taken / completion_date / revised_occurrence /
   *  revised_detection / revised_ap). */
  step6MissingCompletedFields: boolean;
  /** Step 6 (optimization): a not_executed RecommendedAction whose row carries no
   *  risk-disposition reason (control_sufficiency_reason / risk_acceptance_reason)
   *  on its FailureCause (or FailureMode fallback for placeholder rows). */
  step6MissingNotExecutedReason: boolean;
  /** Step 6 (optimization): an S=9-10 + AP=H/M row whose carrier (FailureCause or
   *  FailureMode fallback) has no management_review_evidence. */
  step6MissingMgmtReview: boolean;
  /** Step 6 complete: no completed-action missing completion fields. */
  step6Complete: boolean;
  warnings: number[];
  /** node gaps of the selected structure tools (advisory only, not in warnings, does not block finish). */
  structureGaps: StructureGap[];
}

export function useWizardValidation(
  nodes: GraphNode[],
  edges: GraphEdge[],
  selectedTools: string[] = [],
  toolStructureMap: Record<string, string> = {},
): StepValidation {
  return useMemo(() => {
    const components = nodes.filter(n => n.type === 'Component');
    const functions = nodes.filter(n =>
      n.type === 'ProcessWorkElementFunction' ||
      n.type === 'ProcessItemFunction' ||
      n.type === 'ProcessStepFunction'
    );

    const nodeMap = new Map(nodes.map(n => [n.id, n]));
    const rows = buildRows(nodes, edges);

    const step3Complete = components.length > 0 && components.every(c => {
      return edges.some(e => e.source === c.id && e.type === 'HAS_FUNCTION');
    });

    // Step 4 (Failure analysis) is complete only when every function has a NAMED
    // failure chain: a FailureMode, at least one FailureEffect, and at least
    // one FailureCause — each with a non-empty name. Checking the
    // HAS_FAILURE_MODE edge alone is insufficient: the wizard creates FM/FE/FC
    // with empty names by default (so the AI dropdown doesn't auto-fire on a
    // placeholder), so without name checks a user could finish a DFMEA with
    // blank failure fields.
    const step4Complete = functions.length > 0 && functions.every(f => {
      const fmEdges = edges.filter(ed => ed.source === f.id && ed.type === 'HAS_FAILURE_MODE');
      if (fmEdges.length === 0) return false;
      return fmEdges.every(fe => {
        const fm = nodeMap.get(fe.target);
        if (!fm || !fm.name?.trim()) return false;
        const effectNamed = edges.some(ed =>
          ed.source === fm.id && ed.type === 'EFFECT_OF' && nodeMap.get(ed.target)?.name?.trim()
        );
        if (!effectNamed) return false;
        const causeEdges = edges.filter(ed => ed.target === fm.id && ed.type === 'CAUSE_OF');
        if (causeEdges.length === 0) return false;
        return causeEdges.every(ce => nodeMap.get(ce.source)?.name?.trim());
      });
    });

    const step5MissingCause = rows.some(r => r.failureCauseNodeId == null);
    const step5Unrated = rows.some(r => {
      const cause = r.failureCauseNodeId ? nodeMap.get(r.failureCauseNodeId) : null;
      if (!cause) return false; // cause-less rows are surfaced via step5MissingCause
      const detectionNode = r.detectionControlIds.length > 0
        ? nodeMap.get(r.detectionControlIds[0])
        : null;
      // S = max severity across the mode's effects (0 if none).
      return getRowSeverity(r, nodeMap) === 0
          || (cause.occurrence ?? 0) === 0
          || (detectionNode?.detection ?? 0) === 0;
    });
    const step5MissingControl = rows.some(r => {
      const cause = r.failureCauseNodeId ? nodeMap.get(r.failureCauseNodeId) : null;
      if (!cause) return false; // cause-less rows are surfaced via step5MissingCause
      const pcName = r.preventionControlIds[0] ? nodeMap.get(r.preventionControlIds[0])?.name || '' : '';
      const dcNode = r.detectionControlIds[0] ? nodeMap.get(r.detectionControlIds[0]) : null;
      const dcName = dcNode?.name || '';
      return !pcName.trim() || !dcName.trim();
    });
    const step5Complete = rows.length > 0 && !step5MissingCause && !step5Unrated && !step5MissingControl;

    // Step 6 (optimization): a completed RecommendedAction must carry the
    // 5 completion fields (action_taken / completion_date / revised_occurrence /
    // revised_detection / revised_ap). Mirrors PFMEA step5MissingCompletedFields.
    const step6MissingCompletedFields = rows.some((r) =>
      r.recommendedActionIds.some((raId) => {
        const ra = nodeMap.get(raId);
        if (!ra || ra.status !== 'completed') return false;
        return !(ra.action_taken ?? '').trim()
          || !(ra.completion_date ?? '').trim()
          || !((ra.revised_occurrence ?? 0) > 0)
          || !((ra.revised_detection ?? 0) > 0)
          || !(ra.revised_ap ?? '').trim();
      }));
    // A not_executed RecommendedAction requires a risk-disposition reason on the
    // row's FailureCause (control_sufficiency_reason / risk_acceptance_reason);
    // placeholder rows (no cause) fall back to the FailureMode's reason fields.
    const step6MissingNotExecutedReason = rows.some((r) => {
      const cause = r.failureCauseNodeId ? nodeMap.get(r.failureCauseNodeId) : null;
      const fm = nodeMap.get(r.failureModeNodeId);
      const carrier = cause ?? fm;
      const reasonOk = !!carrier && (
        !!(carrier.control_sufficiency_reason ?? '').trim()
        || !!(carrier.risk_acceptance_reason ?? '').trim()
      );
      return r.recommendedActionIds.some((raId) =>
        nodeMap.get(raId)?.status === 'not_executed' && !reasonOk);
    });
    // S=9-10 + AP=H/M rows require management_review_evidence on the row's
    // FailureCause (or FailureMode fallback for placeholder rows). S = max effect
    // severity (getRowSeverity); AP from the AIAG-VDA lookup (calculateAP).
    const step6MissingMgmtReview = rows.some((r) => {
      const s = getRowSeverity(r, nodeMap);
      const cause = r.failureCauseNodeId ? nodeMap.get(r.failureCauseNodeId) : null;
      const dc = r.detectionControlIds[0] ? nodeMap.get(r.detectionControlIds[0]) : null;
      const ap = calculateAP(s, cause?.occurrence ?? 0, dc?.detection ?? 0);
      if (s < 9 || !['H', 'M'].includes(ap)) return false;
      const carrier = cause ?? nodeMap.get(r.failureModeNodeId);
      return !(carrier?.management_review_evidence ?? '').trim();
    });
    const step6Complete = !step6MissingCompletedFields
      && !step6MissingNotExecutedReason
      && !step6MissingMgmtReview;

    const warnings: number[] = [];
    if (components.length > 0 && !step3Complete) warnings.push(2);
    if (functions.length > 0 && !step4Complete) warnings.push(3);
    if (rows.length > 0 && !step5Complete) warnings.push(4);
    if (rows.length > 0 && !step6Complete) warnings.push(5);

    const structureGaps = structureGapsForTools(selectedTools, toolStructureMap, nodes, edges);

    return { step3Complete, step4Complete, step5Complete, step5MissingCause, step5Unrated, step5MissingControl, step6MissingCompletedFields, step6MissingNotExecutedReason, step6MissingMgmtReview, step6Complete, warnings, structureGaps };
  }, [nodes, edges, selectedTools, toolStructureMap]);
}
