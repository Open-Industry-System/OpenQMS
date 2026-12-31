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

export interface ImpactCandidate {
  fmeaId: string;
  type: FileImpact["type"];
  documentNo: string;
  title: string;
  versionId: string;
  versionLabel: string;
  basis: string;
  token: string;
  confirmed: boolean;
  confirmedAt?: string;
  canChange: boolean;
  enrolled: boolean;
}

export interface ImpactOverview {
  candidates?: ImpactCandidate[];
  reportNo?: string;
  enabled: boolean;
  notices?: string[];
  items?: FileImpact[];
}
