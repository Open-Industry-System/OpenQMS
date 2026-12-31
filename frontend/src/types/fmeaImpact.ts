import type { ImpactRecommendation } from "./pfmeaImpact";

export type ImpactChoice = "update" | "skip" | "verify" | "resolved";

export interface FileImpact {
  taskId: string;
  resultId?: string;
  fmeaId: string;
  documentNo: string;
  title: string;
  type: "DFMEA" | "PFMEA";
  approvedVersionLabel: string;
  status: "running" | "failed" | "completed" | "stale";
  canDecide: boolean;
  canEdit: boolean;
  canResolve: boolean;
  revision?: "pending" | "draft" | "submitted" | "approved";
  latestVersionId?: string;
  latestVersionLabel?: string;
  summary?: string;
  rootCause?: string;
  verification?: string;
  review?: Omit<ImpactRecommendation, "measures"> & {
    measures: (ImpactRecommendation["measures"][number] & { currentControls: string[] })[];
  };
  decisions: { choice: ImpactChoice; reason: string; at: string; by: string }[];
}

export interface ImpactOverview {
  enabled: boolean;
  notices?: string[];
  items?: FileImpact[];
}
