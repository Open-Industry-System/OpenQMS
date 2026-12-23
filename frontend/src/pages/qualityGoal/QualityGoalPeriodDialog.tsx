import { useEffect, useState } from "react";
import { Alert, Button, Descriptions, Empty, Input, List, Modal, Space, Spin } from "antd";
import { isAxiosError } from "axios";
import { useTranslation } from "react-i18next";
import { calculateQualityGoalResult, confirmQualityGoalResult, downloadQualityGoalEvidence, getQualityGoalResult } from "../../api/qualityGoal";
import { usePermission } from "../../hooks/usePermission";
import type { QualityGoal, QualityGoalPeriodResult } from "../../types";

function previousMonth() {
  const current = new Date();
  current.setDate(1);
  current.setMonth(current.getMonth() - 1);
  return `${current.getFullYear()}-${String(current.getMonth() + 1).padStart(2, "0")}`;
}

export default function QualityGoalPeriodDialog({ goal, onClose, onChanged }: {
  goal: QualityGoal;
  onClose: () => void;
  onChanged: () => void;
}) {
  const { t } = useTranslation("qualityGoal");
  const { canCreate, canApprove } = usePermission();
  const [period, setPeriod] = useState(goal.latest_result_period ?? previousMonth());
  const [result, setResult] = useState<QualityGoalPeriodResult>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    setResult(undefined);
    setError("");
    if (!period) return;
    setBusy(true);
    getQualityGoalResult(goal.goal_id, period)
      .then((value) => { if (active) setResult(value); })
      .catch((failure) => {
        if (active && (!isAxiosError(failure) || failure.response?.status !== 404)) {
          setError(t("evidence.loadFailed", "周期实绩加载失败"));
        }
      })
      .finally(() => { if (active) setBusy(false); });
    return () => { active = false; };
  }, [goal.goal_id, period, t]);

  const change = async (operation: "calculate" | "confirm") => {
    if (busy || !period) return;
    setError("");
    setBusy(true);
    try {
      if (operation === "calculate") {
        setResult(await calculateQualityGoalResult(goal.goal_id, period, new Date().toISOString()));
      } else if (result?.result_id) {
        setResult(await confirmQualityGoalResult(goal.goal_id, period, result.result_id));
      }
      onChanged();
    } catch (failure) {
      const detail: unknown = isAxiosError(failure) ? failure.response?.data?.detail : undefined;
      setError(typeof detail === "string" ? detail : t("evidence.operationFailed", "实绩处理失败"));
    } finally {
      setBusy(false);
    }
  };

  function download() {
    downloadQualityGoalEvidence(goal, period).catch(() => setError(t("evidence.downloadFailed", "无法下载本期证据")));
  }

  const stateLabel = {
    achieved: t("achievement.achieved", "达标"), not_achieved: t("achievement.notAchieved", "未达标"),
    data_pending: t("evidence.dataPending", "数据待确认"), no_activity: t("evidence.noActivity", "无业务量"),
  };
  return (
    <Modal open title={t("evidence.details", "实绩明细")} onCancel={onClose} footer={null} width={760}>
      <Space wrap style={{ marginBottom: 16 }}>
        <label>
          {t("evidence.period", "统计月份")}
          <Input aria-label={t("evidence.period", "统计月份")} type="month" value={period}
            onChange={(event) => setPeriod(event.target.value)} disabled={busy} />
        </label>
        {canCreate("quality_goal") && goal.status === "active" && goal.data_source_formula && (
          <Button loading={busy} disabled={!period} onClick={() => change("calculate")}>{t("evidence.calculate", "计算实绩")}</Button>
        )}
        {canApprove("quality_goal") && result?.result_id && !result.confirmed && result.status !== "data_pending" && (
          <Button loading={busy} onClick={() => change("confirm")}>{t("evidence.confirm", "确认实绩")}</Button>
        )}
        {result?.confirmed && <Button onClick={download}>{t("evidence.download", "下载 Excel 证据")}</Button>}
      </Space>
      {error && <Alert type="error" message={error} />}
      {busy ? <Spin /> : !result ? <Empty description={t("evidence.empty", "本期暂无统计结果")} /> : (
        <>
          <Descriptions column={{ xs: 1, sm: 1, md: 1, lg: 2, xl: 2, xxl: 2 }} bordered size="small">
            <Descriptions.Item label={t("table.target", "目标")}>{result.target_value}</Descriptions.Item>
            <Descriptions.Item label={t("table.actual", "实际")}>{result.actual_value == null ? "—" : `${result.actual_value}${result.unit}`}</Descriptions.Item>
            <Descriptions.Item label={t("evidence.counts", "计数依据")}>
              {result.numerator != null && result.denominator != null ? `${result.numerator} / ${result.denominator}` : "—"}
            </Descriptions.Item>
            <Descriptions.Item label={t("table.status", "状态")}>{stateLabel[result.status]}</Descriptions.Item>
          </Descriptions>
          <List dataSource={[...result.sources].sort((left, right) => Number(Boolean(right.exclusion_reason)) - Number(Boolean(left.exclusion_reason)))}
            pagination={result.sources.length > 20 ? { pageSize: 20 } : false}
            renderItem={(source) => (
              <List.Item>
                {source.source_number || source.record_id || source.module}
                {" · "}
                {source.exclusion_reason ? `${source.exclusion_reason}（不计入）` : (source.judgment || `${source.numerator} / ${source.denominator}`)}
              </List.Item>
            )} />
        </>
      )}
    </Modal>
  );
}
