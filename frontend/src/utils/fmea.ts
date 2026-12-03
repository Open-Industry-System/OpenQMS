import type { GraphNode } from "../types";

export function isFmeaRating(score: number): boolean {
  return Number.isInteger(score) && score >= 1 && score <= 10;
}

/**
 * Calculates the Action Priority (AP) based on Severity (S), Occurrence (O), and Detection (D) scores.
 * Ref: AIAG-VDA FMEA Handbook (2019) Appendix C1.5
 * Returns "H" (High), "M" (Medium), "L" (Low), or "" if any score is invalid.
 */
export function calculateAP(s: number, o: number, d: number): "H" | "M" | "L" | "" {
  if (![s, o, d].every(isFmeaRating)) {
    return "";
  }
  // Severity 9-10
  if (s >= 9) {
    if (o >= 6) return "H";
    if (o >= 4) return d >= 2 ? "H" : "M";
    if (o === 3 || o === 2) {
      return d >= 7 ? "H" : d >= 5 ? "M" : "L";
    }
    return "L"; // o === 1
  }

  // Severity 7-8
  if (s >= 7) {
    if (o >= 8) return "H";
    if (o === 6 || o === 7) {
      return d >= 2 ? "H" : "M";
    }
    if (o === 4 || o === 5) {
      return d >= 7 ? "H" : "M";
    }
    if (o === 2 || o === 3) {
      return d >= 5 ? "M" : "L";
    }
    return "L"; // o === 1
  }

  // Severity 4-6
  if (s >= 4) {
    if (o >= 8) {
      return d >= 5 ? "H" : "M";
    }
    if (o === 6 || o === 7) {
      return d >= 2 ? "M" : "L";
    }
    if (o === 4 || o === 5) {
      return d >= 7 ? "M" : "L";
    }
    return "L"; // o <= 3
  }

  // Severity 2-3
  if (s >= 2 && o >= 8) {
    return d >= 5 ? "M" : "L";
  }
  return "L";
}

export function calculateRevisedAP(severity: number, action?: GraphNode) {
  const revisedSeverity = action?.revised_severity ?? 0;
  return calculateAP(
    revisedSeverity === 0 ? severity : revisedSeverity,
    action?.revised_occurrence ?? 0,
    action?.revised_detection ?? 0,
  );
}

export function hasFmeaActionVerification(severity: number, action: GraphNode): boolean {
  return Boolean(
    action.action_taken?.trim()
    && action.completion_date?.trim()
    && action.verification_evidence?.trim()
    && calculateRevisedAP(severity, action),
  );
}
