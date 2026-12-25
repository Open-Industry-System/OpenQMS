export type ImpactConclusion = "impact_found" | "no_impact_found" | "insufficient_evidence";
export type ImpactTaskStatus =
  | "blocked_capability" | "ready" | "queued" | "running" | "paused"
  | "completed" | "no_result" | "failed" | "cancelled";

export interface ImpactTarget {
  fmeaId: string;
  documentNo: string;
  title: string;
  approvedVersionId: string;
  approvedVersionLabel: string;
  hasUnapprovedRevision: boolean;
}

export interface ImpactTaskStatusView {
  taskId: string;
  status: ImpactTaskStatus;
  resultId?: string | null;
}

export interface ImpactOption {
  installationId: string;
  deploymentId: string;
  name: string;
  version: string;
  kind: "local" | "cloud";
}

export interface ImpactResultChoice {
  taskId: string;
  resultId: string;
  approvedVersionLabel: string;
  freshness: "current" | "stale";
  createdAt: string;
}

interface ImpactMeasureReview {
  measureId: string;
  formalRevision: string | null;
  text: string;
  conclusion: ImpactConclusion;
  facts: readonly string[];
  inference?: string;
  reason: string;
  adjustments: readonly string[];
  gaps: readonly string[];
  evidence: readonly { id: string; label: string }[];
}

export interface ImpactRecommendation {
  reportVersionLabel: string;
  approvedVersionLabel: string;
  freshness: "current" | "stale";
  conclusion: ImpactConclusion;
  measures: readonly ImpactMeasureReview[];
}

export interface ImpactEvidence {
  label: string;
  text: string;
}

export interface PfmeaImpactClients {
  listTargets: (
    reportId: string, options: { page: number; pageSize: number }, signal: AbortSignal,
  ) => Promise<{ items: readonly ImpactTarget[]; total: number } | null>;
  listOptions?: (
    reportId: string, target: ImpactTarget, signal: AbortSignal,
  ) => Promise<readonly ImpactOption[] | null>;
  readTask?: (reportId: string, taskId: string, signal: AbortSignal) => Promise<ImpactTaskStatusView | null>;
  launch?: (reportId: string, taskId: string, signal: AbortSignal) => Promise<ImpactTaskStatusView | null>;
  cancel?: (reportId: string, taskId: string, signal: AbortSignal) => Promise<ImpactTaskStatusView | null>;
  listResults?: (
    reportId: string, options: { page: number; pageSize: number }, signal: AbortSignal,
  ) => Promise<{ items: readonly ImpactResultChoice[]; hasMore: boolean } | null>;
  /** A 409 response means the input changed and must be confirmed again. */
  start: (
    reportId: string,
    input: {
      fmeaId: string; approvedVersionId: string; requestKey: string; installationId?: string; deploymentId?: string;
      previousResultId?: string;
    },
    signal: AbortSignal,
  ) => Promise<ImpactTaskStatusView | null>;
  readRecommendation: (
    reportId: string, recommendationId: string, signal: AbortSignal,
  ) => Promise<ImpactRecommendation | null>;
  readEvidence?: (
    reportId: string, recommendationId: string, evidenceId: string, signal: AbortSignal,
  ) => Promise<ImpactEvidence | null>;
}
