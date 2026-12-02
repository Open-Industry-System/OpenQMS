import { useMemo } from 'react';
import type { GraphNode, GraphEdge } from '../types';
import { buildRows, getRowSeverity } from '../utils/fmeaTable';
import { calculateAP, hasFmeaActionVerification, isFmeaRating } from '../utils/fmea';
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
  /** Step 6 (optimization): a completed action is missing actual results or valid revised scores. */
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
  /** 所选结构类工具对应的节点缺口（仅建议，不进 warnings、不阻塞 finish）。 */
  structureGaps: StructureGap[];
}

export function useWizardValidation(
  nodes: GraphNode[],
  edges: GraphEdge[],
  selectedTools: string[] = [],
  toolStructureMap: Record<string, string> = {},
): StepValidation {
  return useMemo(() => {
    const structure = nodes.filter(n => ['System', 'Subsystem', 'Component'].includes(n.type));
    const functions = nodes.filter(n => n.type.endsWith('Function'));

    const nodeMap = new Map(nodes.map(n => [n.id, n]));
    const rows = buildRows(nodes, edges);

    const functionsOf = (partId: string) => functions.filter(fn =>
      edges.some(e => e.source === partId && e.target === fn.id && e.type === 'HAS_FUNCTION'),
    );
    const step3Complete = structure.some(part => part.type === 'Component') && structure.every(part => {
      const owned = functionsOf(part.id);
      if (!owned.length || owned.some(fn => !fn.name.trim())) return false;
      if (part.type === 'System') return true;
      const relation = part.type === 'Subsystem' ? 'HAS_PROCESS_STEP' : 'HAS_WORK_ELEMENT';
      const parentType = part.type === 'Subsystem' ? 'System' : 'Subsystem';
      const parentIds = edges.filter(e => e.target === part.id && e.type === relation && nodeMap.get(e.source)?.type === parentType)
        .map(e => e.source);
      const parentFunctionIds = new Set(parentIds.flatMap(id => functionsOf(id).map(fn => fn.id)));
      return owned.every(fn => edges.some(e =>
        e.target === fn.id && e.type === 'FUNCTION_MAPPED_TO' && parentFunctionIds.has(e.source),
      ));
    });

    const functionIds = new Set(functions.map(fn => fn.id));
    const failureModeIds = new Set(edges.filter(e => e.type === 'HAS_FAILURE_MODE' && functionIds.has(e.source)).map(e => e.target));
    const step4Complete = failureModeIds.size > 0 && [...failureModeIds].every(modeId => {
      if (!nodeMap.get(modeId)?.name?.trim()) return false;
      const effects = edges.filter(e => e.source === modeId && e.type === 'EFFECT_OF');
      const causes = edges.filter(e => e.target === modeId && e.type === 'CAUSE_OF');
      return effects.length > 0 && effects.every(e => nodeMap.get(e.target)?.name?.trim())
        && causes.length > 0 && causes.every(e => nodeMap.get(e.source)?.name?.trim());
    });

    const step5MissingCause = rows.some(r => r.failureCauseNodeId == null);
    const step5Unrated = rows.some(r => {
      const cause = r.failureCauseNodeId ? nodeMap.get(r.failureCauseNodeId) : null;
      if (!cause) return false; // cause-less rows are surfaced via step5MissingCause
      const detectionNode = r.detectionControlIds.length > 0
        ? nodeMap.get(r.detectionControlIds[0])
        : null;
      return !isFmeaRating(getRowSeverity(r, nodeMap))
          || !isFmeaRating(cause.occurrence ?? 0)
          || !isFmeaRating(detectionNode?.detection ?? 0);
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

    const step6MissingCompletedFields = rows.some((r) =>
      r.recommendedActionIds.some((raId) => {
        const ra = nodeMap.get(raId);
        return ra?.status === 'completed' && !hasFmeaActionVerification(getRowSeverity(r, nodeMap), ra);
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
    if (structure.some(part => part.type === 'Component') && !step3Complete) warnings.push(2);
    if (functions.length > 0 && !step4Complete) warnings.push(3);
    if (rows.length > 0 && !step5Complete) warnings.push(4);
    if (rows.length > 0 && !step6Complete) warnings.push(5);

    const structureGaps = structureGapsForTools(selectedTools, toolStructureMap, nodes, edges);

    return { step3Complete, step4Complete, step5Complete, step5MissingCause, step5Unrated, step5MissingControl, step6MissingCompletedFields, step6MissingNotExecutedReason, step6MissingMgmtReview, step6Complete, warnings, structureGaps };
  }, [nodes, edges, selectedTools, toolStructureMap]);
}
