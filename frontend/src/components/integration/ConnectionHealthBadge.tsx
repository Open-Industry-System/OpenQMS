import { useTranslation } from "react-i18next";
import { StatusBadge } from "../design";
import type { ConnectionHealth } from "../../types/integrationHealth";

export default function ConnectionHealthBadge({ active, health }: { active: boolean; health?: ConnectionHealth }) {
  const { t } = useTranslation("common");
  if (health?.status === "failed") {
    return <>
      <StatusBadge status="failed">{t("connectionHealth.failed")}</StatusBadge>
      <div>{t(`connectionHealth.reasons.${health.failure_reason ?? "check_sync"}`)}</div>
      {!active && <div>{t("connectionHealth.inactive")}</div>}
    </>;
  }
  if (!active) return <StatusBadge status="draft">{t("connectionHealth.inactive")}</StatusBadge>;
  if (health?.status === "healthy") return <StatusBadge status="ok">{t("connectionHealth.healthy")}</StatusBadge>;
  return <StatusBadge status="pending">{t("connectionHealth.unverified")}</StatusBadge>;
}
