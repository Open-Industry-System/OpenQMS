import React, { useState } from "react";
import { Drawer, Button, Space, Input, message, Descriptions } from "antd";
import { useTranslation } from "react-i18next";
import type { SupplierRiskAlert } from "../../../types";
import { riskAlertApi } from "../../../api/supplierRisk";
import { usePermission } from "../../../hooks/usePermission";

interface Props {
  alert: SupplierRiskAlert | null;
  open: boolean;
  onClose: () => void;
}

const HandleAlertDrawer: React.FC<Props> = ({ alert, open, onClose }) => {
  const { t } = useTranslation("supplierRisk");
  const { t: tc } = useTranslation("common");
  const [note, setNote] = useState("");
  const [loading, setLoading] = useState(false);
  const [containment, setContainment] = useState("");
  const [affectedLots, setAffectedLots] = useState("");
  const [verification, setVerification] = useState("");
  const [followUp, setFollowUp] = useState("");
  const [exclusionSources, setExclusionSources] = useState("");
  const { canEdit, canApprove } = usePermission();

  if (!alert) return null;
  const editable = canEdit("supplier_risk");
  const reviewer = canApprove("supplier_risk") && canApprove("supplier");
  const activeReview = ["acknowledged", "action_taken", "review_pending"].includes(alert.status);

  const handle = async (action: string) => {
    if (action === "ignore" && !note.trim()) {
      message.warning(t("handleDrawer.messages.ignoreReasonRequired"));
      return;
    }
    setLoading(true);
    try {
      const lots = affectedLots.split(/[\n,，]/).map(lot => lot.trim()).filter(Boolean);
      const sources = exclusionSources.split(/[\n,，]/).map(source => source.trim()).filter(Boolean);
      await riskAlertApi.handle(alert.alert_id, {
        action, note: note.trim() || undefined,
        ...(action === "submit_review" && { containment, affected_lots: lots, verification, follow_up: followUp }),
        ...(action === "ignore" && { exclusion_sources: sources }),
      });
      message.success(t("handleDrawer.messages.operationSuccess"));
      onClose();
    } catch {
      message.error(t("handleDrawer.messages.operationFailed"));
    } finally {
      setLoading(false);
    }
  };

  const createScar = async () => {
    setLoading(true);
    try {
      await riskAlertApi.createScar(alert.alert_id);
      message.success(t("handleDrawer.messages.scarCreated"));
      onClose();
    } catch {
      message.error(t("handleDrawer.messages.createFailed"));
    } finally {
      setLoading(false);
    }
  };

  const createCapa = async () => {
    setLoading(true);
    try {
      await riskAlertApi.createCapa(alert.alert_id);
      message.success(t("handleDrawer.messages.capaCreated"));
      onClose();
    } catch {
      message.error(t("handleDrawer.messages.createFailed"));
    } finally {
      setLoading(false);
    }
  };

  const retryDelivery = async (deliveryId: string) => {
    setLoading(true);
    try {
      await riskAlertApi.retryDelivery(alert.alert_id, deliveryId);
      onClose();
    } catch {
      message.error(t("handleDrawer.messages.operationFailed"));
    } finally {
      setLoading(false);
    }
  };

  const RISK_COLORS: Record<string, string> = {
    low: "#52c41a",
    medium: "#faad14",
    high: "#fa8c16",
    critical: "#f5222d",
  };

  return (
    <Drawer title={t("handleDrawer.title", { supplier_name: alert.supplier_name })} open={open} onClose={onClose} width={420}>
      <Space direction="vertical" style={{ width: "100%" }} size="middle">
        <Descriptions column={1} size="small" bordered>
          <Descriptions.Item label={t("handleDrawer.labels.riskLevel")}>
            <span style={{ color: RISK_COLORS[alert.risk_level], fontWeight: 600 }}>
              {alert.risk_level}
            </span>
          </Descriptions.Item>
          <Descriptions.Item label={t("handleDrawer.labels.totalScore")}>{alert.risk_score}</Descriptions.Item>
          <Descriptions.Item label={t("handleDrawer.labels.qualityScore")}>{alert.quality_score}</Descriptions.Item>
          <Descriptions.Item label={t("handleDrawer.labels.deliveryScore")}>{alert.delivery_score}</Descriptions.Item>
          <Descriptions.Item label={t("handleDrawer.labels.complianceScore")}>{alert.compliance_score}</Descriptions.Item>
          <Descriptions.Item label={t("handleDrawer.labels.currentStatus")}>{alert.status}</Descriptions.Item>
          {alert.rule_version && <Descriptions.Item label={t("handleDrawer.evidence.ruleVersion")}>{alert.rule_version}</Descriptions.Item>}
        </Descriptions>

        {alert.closure_evidence && <Descriptions column={1} size="small" bordered>
          <Descriptions.Item label={t("handleDrawer.evidence.containment")}>{alert.closure_evidence.containment}</Descriptions.Item>
          <Descriptions.Item label={t("handleDrawer.evidence.affectedLots")}>{alert.closure_evidence.affected_lots.join(" / ")}</Descriptions.Item>
          <Descriptions.Item label={t("handleDrawer.evidence.verification")}>{alert.closure_evidence.verification}</Descriptions.Item>
          <Descriptions.Item label={t("handleDrawer.evidence.followUp")}>{alert.closure_evidence.follow_up}</Descriptions.Item>
        </Descriptions>}
        {editable && activeReview && alert.status !== "review_pending" && <>
          <Input aria-label={t("handleDrawer.evidence.containment")} placeholder={t("handleDrawer.evidence.containment")} value={containment} onChange={event => setContainment(event.target.value)} maxLength={1000} />
          <Input aria-label={t("handleDrawer.evidence.affectedLots")} placeholder={t("handleDrawer.evidence.affectedLots")} value={affectedLots} onChange={event => setAffectedLots(event.target.value)} />
          <Input aria-label={t("handleDrawer.evidence.verification")} placeholder={t("handleDrawer.evidence.verification")} value={verification} onChange={event => setVerification(event.target.value)} maxLength={1000} />
          <Input aria-label={t("handleDrawer.evidence.followUp")} placeholder={t("handleDrawer.evidence.followUp")} value={followUp} onChange={event => setFollowUp(event.target.value)} maxLength={1000} />
          <Button type="primary" loading={loading} disabled={![containment, affectedLots, verification, followUp].every(value => value.trim())}
            onClick={() => handle("submit_review")}>{t("handleDrawer.evidence.submit")}</Button>
        </>}

        {reviewer && (alert.status === "open" || alert.status === "review_pending") && <Input.TextArea
          placeholder={t("handleDrawer.notePlaceholder")}
          value={note}
          onChange={(e) => setNote(e.target.value)}
          rows={3}
        />}
        {reviewer && alert.status === "open" && <Input value={exclusionSources} onChange={event => setExclusionSources(event.target.value)}
          aria-label={t("handleDrawer.evidence.exclusionSources")} placeholder={t("handleDrawer.evidence.exclusionSources")} />}

        <Space wrap>
          {editable && alert.status === "open" && <Button onClick={() => handle("acknowledge")} loading={loading}>
            {t("handleDrawer.actions.acknowledge")}
          </Button>}
          {reviewer && alert.status === "open" && <Button onClick={() => handle("ignore")} loading={loading} disabled={!note.trim() || !exclusionSources.trim()}>
            {t("handleDrawer.actions.ignore")}
          </Button>}
          {reviewer && alert.status === "review_pending" && <Button onClick={() => handle("close")} loading={loading} disabled={!note.trim()}>
            {tc("actions.close")}
          </Button>}
        </Space>

        {!!alert.notification_deliveries?.length && <Descriptions column={1} size="small" bordered
          title={t("handleDrawer.evidence.deliveries")}>
          {alert.notification_deliveries.map(delivery => (
            <Descriptions.Item key={delivery.id} label={delivery.channel_type}>
              <Space wrap>
                {t(`handleDrawer.evidence.deliveryStatus.${delivery.status}`)}
                {reviewer && delivery.status === "failed" && (
                  <Button size="small" loading={loading} onClick={() => retryDelivery(delivery.id)}>
                    {t("handleDrawer.evidence.retry")}
                  </Button>
                )}
              </Space>
            </Descriptions.Item>
          ))}
        </Descriptions>}

        <Space wrap>
          {editable && canEdit("scar") && !alert.linked_scar_id && <Button type="primary" onClick={createScar} loading={loading}>
            {t("handleDrawer.actions.createScar")}
          </Button>}
          {editable && canEdit("capa") && !alert.linked_capa_id && <Button type="primary" onClick={createCapa} loading={loading}>
            {t("handleDrawer.actions.createCapa")}
          </Button>}
        </Space>
      </Space>
    </Drawer>
  );
};

export default HandleAlertDrawer;
