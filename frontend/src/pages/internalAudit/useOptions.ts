import { useTranslation } from "react-i18next";

export function useAuditTypeMap(): Record<string, string> {
  const { t } = useTranslation("internalAudit");
  return {
    system: t("auditType.system"),
    process: t("auditType.process"),
    product: t("auditType.product"),
  };
}

export function useAuditStatusColor(): Record<string, string> {
  return {
    planned: "info",
    in_progress: "warning",
    suspended: "warning",
    completed: "success",
    cancelled: "info",
  };
}

export function useAuditStatusMap(): Record<string, string> {
  const { t } = useTranslation("internalAudit");
  return {
    planned: t("status.audit.planned"),
    in_progress: t("status.audit.in_progress"),
    suspended: t("status.audit.suspended", "已暂停"),
    completed: t("status.audit.completed"),
    cancelled: t("status.audit.cancelled"),
  };
}

export function useFindingTypeMap(): Record<string, { label: string; color: string }> {
  const { t } = useTranslation("internalAudit");
  return {
    major_nc: { label: t("findingType.major_nc"), color: "error" },
    minor_nc: { label: t("findingType.minor_nc"), color: "warning" },
    ofi: { label: t("findingType.ofi"), color: "info" },
    observation: { label: t("findingType.observation"), color: "info" },
  };
}

export function useFindingStatusMap(): Record<string, { label: string; color: string }> {
  const { t } = useTranslation("internalAudit");
  return {
    open: { label: t("status.finding.open"), color: "error" },
    in_progress: { label: t("status.finding.in_progress"), color: "warning" },
    verified: { label: t("status.finding.verified"), color: "info" },
    closed: { label: t("status.finding.closed"), color: "success" },
  };
}

export function useResultOptions(): { value: string; label: string }[] {
  const { t } = useTranslation("internalAudit");
  // Values are backend data keys (Chinese), labels are localized
  return [
    { value: "符合", label: t("resultOptions.conform.label") },
    { value: "不符合", label: t("resultOptions.nonConform.label") },
    { value: "not_applicable", label: t("resultOptions.notApplicable.label") },
    { value: "not_covered", label: t("resultOptions.notCovered.label", "未覆盖") },
  ];
}
