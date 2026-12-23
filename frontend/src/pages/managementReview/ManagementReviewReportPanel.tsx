import { useState, useEffect } from "react";
import { Button, Space, Collapse, Spin, message, Modal, Empty, Alert, Input } from "antd";
import { useTranslation } from "react-i18next";
import {
  generateReport, saveReportDraft, finalizeReport, reopenReport,
  listReportVersions, exportReport, downloadReviewWorkbook,
} from "../../api/managementReview";
import { useAuthStore } from "../../store/authStore";
import { usePermission } from "../../hooks/usePermission";
import { DataCard, StatusBadge } from "../../components/design";
import type {
  ManagementReview,
  ManagementReviewReport,
  ManagementReviewReportSection,
  ReviewReportVersion,
  ReviewOutput,
} from "../../types";
import ReportSectionEditor from "./ReportSectionEditor";
import ReportVersionList from "./ReportVersionList";
import ReviewDecisionEditor from "./ReviewDecisionEditor";
import { useReportStatusMap, useReportStatusColor } from "./useOptions";

interface Props {
  review: ManagementReview;
  outputs: ReviewOutput[];
  onReviewChange: (review: ManagementReview) => void;
}

export default function ManagementReviewReportPanel({ review, outputs, onReviewChange }: Props) {
  const { t } = useTranslation("managementReview");
  const { t: tc } = useTranslation("common");
  const { canCreate, canApprove } = usePermission();
  const userId = useAuthStore(store => store.user?.user_id);
  const statusMap = useReportStatusMap();
  const statusColor = useReportStatusColor();

  const [report, setReport] = useState<ManagementReviewReport | null>(review.generated_report);
  const [versions, setVersions] = useState<ReviewReportVersion[]>([]);
  const [loading, setLoading] = useState(false);
  const [previewVersion, setPreviewVersion] = useState<ReviewReportVersion | null>(null);
  const [revisionOpen, setRevisionOpen] = useState(false);
  const [revisionReason, setRevisionReason] = useState("");
  const [decisionOpen, setDecisionOpen] = useState(false);
  const [dirty, setDirty] = useState(false);
  const readOnly = review.status === "closed" || review.report_status === "final";
  const canManage = canCreate("management_review");
  const canSign = canApprove("management_review") && userId === review.chair_person_id;
  const selectedFormalVersion = previewVersion?.version_no || versions[0]?.version_no;

  // Only rehydrate report data when switching reviews, not on every parent re-render
  useEffect(() => {
    setReport(review.generated_report);
    setDirty(false);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [review.review_id]);

  // Load versions on review change (history may exist even after reopen to draft)
  useEffect(() => {
    if (canManage) loadVersions().catch(() => setVersions([]));
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [review.review_id, canManage]);

  const loadVersions = async () => {
    const data = await listReportVersions(review.review_id);
    setVersions(data);
  };

  const handleGenerate = async () => {
    if (review.report_status === "draft" && report) {
      Modal.confirm({
        title: t("report.regenerateConfirmTitle", "确认重新生成？"),
        content: t("report.regenerateConfirmContent", "重新生成将覆盖当前草稿中的人工编辑内容。"),
        onOk: async () => {
          await doGenerate();
        },
      });
      return;
    }
    await doGenerate();
  };

  const doGenerate = async (useLLM = true) => {
    setLoading(true);
    try {
      const data = await generateReport(review.review_id, useLLM);
      setReport(data.generated_report);
      setDirty(false);
      onReviewChange({ ...review, report_status: data.report_status, generated_report: data.generated_report });
      message.success(tc("messages.operationSuccess", "报告生成成功"));
    } catch (e: any) {
      message.error(e.response?.data?.detail || tc("messages.operationFailed", "生成失败"));
    } finally {
      setLoading(false);
    }
  };

  const handleSave = async (candidate = report) => {
    if (!candidate) return;
    try {
      const data = await saveReportDraft(review.review_id, candidate);
      setReport(data.generated_report);
      setDirty(false);
      setDecisionOpen(false);
      onReviewChange({ ...review, report_status: data.report_status, generated_report: data.generated_report });
      message.success(t("messages.saveDraftSuccess", "草稿已保存"));
    } catch (e: any) {
      message.error(e.response?.data?.detail || tc("messages.saveFailed", "保存失败"));
    }
  };

  const handleFinalize = async () => {
    const snapshotId = report?.snapshot_id || (typeof review.data_package?.snapshot_id === "string" ? review.data_package.snapshot_id : undefined);
    if (!snapshotId || dirty) return;
    try {
      const version = await finalizeReport(review.review_id, snapshotId, report?.draft_version || (versions[0]?.version_no || 0) + 1);
      setVersions((prev) => [version, ...prev]);
      setReport(version.content);
      onReviewChange({ ...review, report_status: "final", generated_report: version.content });
      message.success(t("messages.finalizeSuccess", "报告已定稿归档"));
    } catch (e: any) {
      message.error(e.response?.data?.detail || t("messages.finalizeFailed", "定稿失败"));
    }
  };

  const handleReopen = async () => {
    try {
      const updated = await reopenReport(review.review_id, revisionReason.trim(), versions[0]?.version_no);
      onReviewChange(updated);
      setRevisionOpen(false);
      message.success(t("messages.reopenSuccess", "报告已重新打开"));
    } catch (e: any) {
      message.error(e.response?.data?.detail || t("messages.reopenFailed", "重新打开失败"));
    }
  };

  const handleExport = async () => {
    try {
      const data = await exportReport(review.review_id, selectedFormalVersion);
      const blob = new Blob([data.markdown], { type: "text/markdown" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `${review.doc_no}-V${selectedFormalVersion}-报告.md`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e: any) {
      message.error(e.response?.data?.detail || tc("messages.operationFailed", "导出失败"));
    }
  };

  const updateSection = (index: number, section: ManagementReviewReportSection) => {
    if (!report) return;
    const sections = [...report.sections];
    sections[index] = section;
    setReport({ ...report, sections });
    setDirty(true);
  };

  const collapseItems = report?.sections.map((section, index) => ({
    key: section.key,
    label: section.title,
    children: (
      <ReportSectionEditor
        section={section}
        readOnly={readOnly}
        onChange={(s) => updateSection(index, s)}
      />
    ),
  })) || [];

  const handleRestorePreview = () => {
    if (!previewVersion) return;
    Modal.confirm({
      title: t("report.restoreConfirmTitle", "恢复为草稿？"),
      content: t("report.restoreConfirmContent", "将历史版本 v{{version}} 的内容恢复为当前草稿，当前草稿内容将被覆盖。", { version: previewVersion.version_no }),
      onOk: () => {
        setReport(previewVersion.content);
        setDirty(true);
        setPreviewVersion(null);
        message.success(t("messages.restoreSuccess", "已恢复为草稿"));
      },
    });
  };

  return (
    <DataCard title={t("card.report", "管理评审报告")}>
      <Space direction="vertical" style={{ width: "100%" }}>
        <Space wrap>
          <span>{t("report.statusLabel", "报告状态：")}<StatusBadge status={statusColor[review.report_status] || "default"}>{statusMap[review.report_status]}</StatusBadge></span>
          {!readOnly && canCreate("management_review") && (
            <Button type="primary" onClick={handleGenerate} loading={loading}>
              {report ? t("actions.regenerate", "重新生成") : t("actions.generateReport", "AI 生成报告")}
            </Button>
          )}
          {!readOnly && canManage && !report && <Button onClick={() => doGenerate(false)}>按材料起草</Button>}
          {!readOnly && canCreate("management_review") && report && (
            <Button onClick={() => handleSave()}>{t("actions.saveDraft", "保存草稿")}</Button>
          )}
          {!readOnly && canManage && report && (
            <Button onClick={() => setDecisionOpen(true)}>确认体系结论与决定</Button>
          )}
          {review.status === "in_review" && review.report_status === "draft" && canSign && report && (
            <Button type="primary" danger disabled={dirty || Boolean(previewVersion)} onClick={handleFinalize}>{t("actions.finalize", "定稿归档")}</Button>
          )}
          {review.report_status === "final" && canSign && review.status !== "closed" && (
            <Button onClick={() => { setRevisionReason(""); setRevisionOpen(true); }}>{t("actions.reopenEdit", "重新打开编辑")}</Button>
          )}
          {canManage && selectedFormalVersion && (
            <>
              <Button onClick={handleExport}>{t("actions.exportMarkdown", "导出 Markdown")}</Button>
              <Button onClick={() => downloadReviewWorkbook(review.review_id, review.doc_no, selectedFormalVersion)
                .catch(() => message.error("所选正式版本暂无法导出完整 Excel 证据包"))}>下载 Excel 证据包</Button>
            </>
          )}
        </Space>

        <div style={{ display: "flex", flexWrap: "wrap", gap: 16 }}>
          <div style={{ flex: "1 1 320px", minWidth: 0 }}>
            {previewVersion ? (
              <Spin spinning={loading}>
                <Alert
                  message={t("report.previewingVersion", "正在预览历史版本 v{{version}}", { version: previewVersion.version_no })}
                  type="info"
                  showIcon
                  action={
                    <Space wrap>
                      {!readOnly && canCreate("management_review") && report?.snapshot_id === previewVersion.content.snapshot_id && (
                        <Button size="small" onClick={handleRestorePreview}>{t("actions.restoreDraft", "恢复为草稿")}</Button>
                      )}
                      <Button size="small" onClick={() => setPreviewVersion(null)}>{t("actions.cancelPreview", "取消预览")}</Button>
                    </Space>
                  }
                  style={{ marginBottom: 12 }}
                />
                <Collapse items={previewVersion.content.sections.map((section, _index) => ({
                  key: section.key,
                  label: section.title,
                  children: (
                    <ReportSectionEditor
                      section={section}
                      readOnly={true}
                      onChange={() => {}}
                    />
                  ),
                }))} />
              </Spin>
            ) : report ? (
              <Spin spinning={loading}>
                <Collapse items={collapseItems} />
              </Spin>
            ) : (
              <Empty description={canManage ? t("report.noReportData", "暂无报告数据") : "当前账号查看共享摘要"} />
            )}
          </div>
          {versions.length > 0 && (
            <div style={{ width: 240, maxWidth: "100%" }}>
              <DataCard title={t("card.historyVersions", "历史版本")} noPadding>
                <ReportVersionList
                  versions={versions}
                  onSelect={(v) => setPreviewVersion(v)}
                />
              </DataCard>
            </div>
          )}
        </div>
      </Space>
      {decisionOpen && report && <ReviewDecisionEditor review={review} report={report} outputs={outputs}
        onClose={() => setDecisionOpen(false)} onConfirm={candidate => handleSave(candidate)} />}
      <Modal title="登记报告修订原因" open={revisionOpen} onCancel={() => setRevisionOpen(false)} onOk={handleReopen}
        okButtonProps={{ disabled: !revisionReason.trim() }}>
        <Input.TextArea aria-label="修订原因" value={revisionReason} onChange={event => setRevisionReason(event.target.value)} rows={3} />
      </Modal>
    </DataCard>
  );
}
