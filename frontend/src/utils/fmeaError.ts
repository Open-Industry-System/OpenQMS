import type { TFunction } from "i18next";

/**
 * Map known English backend error details to localised text.
 * FMEA The FMEA backend returns a few errors in English (duplicate number / invalid state transition / not found);
 * all other messages are passed through unchanged.
 */
export function formatFMEAError(detail: string | undefined, t: TFunction): string {
  if (!detail) return "";

  // FMEA document number 'XXX' already exists.
  const dup = detail.match(/document number '([^']+)' already exists/i);
  if (dup) return t("messages.documentNoExists", { no: dup[1] });

  // Cannot transition from X to Y. Allowed: [...]
  const tr = detail.match(/^Cannot transition from (\w+) to (\w+)\. Allowed: (.+)$/);
  if (tr) return t("messages.cannotTransition", { from: tr[1], to: tr[2], allowed: tr[3] });

  if (/^FMEA not found$/i.test(detail)) return t("messages.notFound");

  return detail;
}
