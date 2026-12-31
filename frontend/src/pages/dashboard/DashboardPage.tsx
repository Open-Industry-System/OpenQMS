import { useEffect, useState, useCallback, useRef, useMemo } from "react";
import { Button, Descriptions, Empty, List, Modal, Segmented, Space, Tag, App } from "antd";
import {
  EditOutlined,
  CheckOutlined,
  CloseOutlined,
  ReloadOutlined,
  RollbackOutlined,
} from "@ant-design/icons";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";
import DashboardGrid from "../../components/dashboard/DashboardGrid";
import WidgetLibraryPanel from "../../components/dashboard/WidgetLibraryPanel";
import {
  getDashboardLayout,
  saveDashboardLayout,
  getDashboardWidgets,
  getWorkbenchTaskView,
  type WorkbenchTaskSummary,
  type WorkbenchTaskView,
} from "../../api/dashboard";
import { useAuthStore } from "../../store/authStore";
import { useProductLineStore } from "../../store/productLineStore";
import { usePermission } from "../../hooks/usePermission";
import { DataCard, PageShell } from "../../components/design";
import { isConfiguredWritableDemoAccount } from "../../config/publicDemo";
import type {
  WidgetLayoutItem,
  DashboardLayoutConfig,
  DashboardWidgetsData,
  QualityGoalWorkbenchTask,
} from "../../components/dashboard/widgets/types";
import {
  createWidgetLayoutItem,
  filterLayoutByPermission,
  clampWidgetSize,
} from "../../components/dashboard/dashboardLayoutUtils";
import { useAgentTaskContext } from "../../components/agent/AgentTaskContext";
import { StartInvestigation, InvestigationRow } from "./WorkbenchInvestigation";
import WorkbenchGroupData from "./WorkbenchGroupData";
import WorkbenchQualityData from "./WorkbenchQualityData";
import "./DashboardPage.css";

const DEFAULT_LAYOUT: DashboardLayoutConfig = {
  lg: [
    { i: "kpi-pending", type: "kpi_pending_actions", x: 0, y: 0, w: 3, h: 2 },
    { i: "kpi-overdue", type: "kpi_overdue_tasks", x: 3, y: 0, w: 3, h: 2 },
    { i: "kpi-risk", type: "kpi_high_risk_items", x: 6, y: 0, w: 3, h: 2 },
    { i: "kpi-trend", type: "kpi_month_trend", x: 9, y: 0, w: 3, h: 2 },
    { i: "alert-fmea", type: "alert_high_rpn_fmea", x: 0, y: 2, w: 4, h: 4 },
    { i: "alert-capa", type: "alert_overdue_capa", x: 4, y: 2, w: 4, h: 4 },
    { i: "alert-ppm", type: "alert_high_ppm_suppliers", x: 8, y: 2, w: 4, h: 4 },
    { i: "recent-actions", type: "recent_actions", x: 0, y: 6, w: 12, h: 3 },
  ],
};

/** Detect overlapping or out-of-bounds widgets in the lg layout. */
function isLayoutCorrupted(layout: WidgetLayoutItem[]): boolean {
  for (const item of layout) {
    if (item.x < 0 || item.y < 0 || item.w <= 0 || item.h <= 0) return true;
    if (item.x + item.w > 12) return true;
  }
  for (let i = 0; i < layout.length; i++) {
    for (let j = i + 1; j < layout.length; j++) {
      const a = layout[i];
      const b = layout[j];
      const overlapX = a.x < b.x + b.w && a.x + a.w > b.x;
      const overlapY = a.y < b.y + b.h && a.y + a.h > b.y;
      if (overlapX && overlapY) return true;
    }
  }
  return false;
}

function createEmptyData(): DashboardWidgetsData {
  return {
    kpi: {},
    alerts: {},
    recent_actions: [],
    spc: {},
    msa: {},
    iqc: {},
    mes: {},
    supplier: {},
    quality_trend: {},
    errors: {},
  };
}

export default function DashboardPage() {
  const tasks = useAgentTaskContext();
  return <ScopedDashboard key={tasks?.scope} />;
}

function ScopedDashboard() {
  const tasks = useAgentTaskContext();
  const { t } = useTranslation("dashboard");
  const { t: tc } = useTranslation("common");
  const { t: tScar } = useTranslation("scar");
  const { message } = App.useApp();
  const productLine = useProductLineStore((s) => s.selected);
  const factoryId = useAuthStore((s) => s.currentFactoryId);
  const userId = useAuthStore((s) => s.user?.user_id);
  const username = useAuthStore((s) => s.user?.username);
  const { canEdit, canView, canApprove } = usePermission();
  const investigations = !!tasks?.available && canView("capa");
  const canEditDashboard = canEdit("dashboard");
  const canStartDemoFmea = canEdit("fmea") && isConfiguredWritableDemoAccount(username);
  const canSeeGroup = canView("group") && (canApprove("group") || canApprove("dashboard"));

  const [layout, setLayout] = useState<WidgetLayoutItem[]>(() =>
    DEFAULT_LAYOUT.lg.map((item) => ({ ...item }))
  );
  const [editLayout, setEditLayout] = useState<WidgetLayoutItem[] | null>(null);
  const [pendingLayout, setPendingLayout] = useState<"save" | "reset" | null>(null);
  const [isEditing, setIsEditing] = useState(false);
  const [data, setData] = useState<DashboardWidgetsData>(createEmptyData);
  const [showQualityGoals, setShowQualityGoals] = useState(false);
  const [qualityTask, setQualityTask] = useState<QualityGoalWorkbenchTask>();
  const [loading, setLoading] = useState(true);
  const [refreshRevision, setRefreshRevision] = useState(0);
  const [taskView, setTaskView] = useState<"mine" | WorkbenchTaskView>();

  const [taskPage, setTaskPage] = useState(1);
  const [otherTasks, setOtherTasks] = useState<{ items: WorkbenchTaskSummary[]; total: number }>();
  const [taskRevision, setTaskRevision] = useState(0);
  const refreshTasks = useCallback(() => {
    setData(previous => ({ ...previous, my_tasks: previous.my_tasks?.filter(task => task.task_kind !== "agent_investigation") }));
    setOtherTasks(undefined);
    setTaskRevision(n => n + 1);
  }, []);
  const mine = data.my_tasks?.filter(task => investigations || task.task_kind !== "agent_investigation");
  const activeTaskView = taskView ?? (mine?.length === 0 ? "shared" : "mine");
  const others = otherTasks?.items.filter(task => investigations ||
    (task.task_kind !== "agent_investigation" && task.task_kind !== "agent_shared_result"));
  const [otherTaskError, setOtherTaskError] = useState(false);
  const requestNumber = useRef(0);

  const fetchData = useCallback(async () => {
    const request = ++requestNumber.current;
    setLoading(true);
    try {
      const layoutResp = await getDashboardLayout();
      let loadedLayout = (layoutResp.layout_config?.lg ?? DEFAULT_LAYOUT.lg).filter(
        (item) => !!item.type
      );
      if (isLayoutCorrupted(loadedLayout)) {
        console.warn("Dashboard layout corrupted; resetting to default", loadedLayout);
        loadedLayout = DEFAULT_LAYOUT.lg.map((item) => ({ ...item }));
      }
      if (requestNumber.current !== request) return null;
      loadedLayout = filterLayoutByPermission(loadedLayout, canView);
      setLayout(loadedLayout);

      const widgetTypes = [...new Set(loadedLayout.map((w) => w.type))];
      const widgetsResp = await getDashboardWidgets(widgetTypes, productLine || undefined);
      return requestNumber.current === request ? widgetsResp : null;
    } catch (e) {
      console.error("Dashboard fetch error:", e);
      if (requestNumber.current === request) {
        setData(createEmptyData());
        message.error(t("messages.loadFailed", "仪表盘加载失败"));
      }
      return null;
    } finally {
      if (requestNumber.current === request) setLoading(false);
    }
  }, [productLine, factoryId, userId, canView, t, message]);

  useEffect(() => {
    let cancelled = false;
    fetchData().then((widgetsResp) => {
      // Drop the result if a later product-line switch superseded this fetch
      // (resolved out of order) — prevents overwriting `data` with stale rows.
      if (!cancelled && widgetsResp) setData(widgetsResp);
    });
    return () => { cancelled = true; };
  }, [fetchData, refreshRevision]);

  useEffect(() => {
    if (!investigations || tasks.open || isEditing) return;
    const check = () => setTaskRevision(n => n + 1);
    window.addEventListener("focus", check);
    const timer = window.setInterval(() => { if (!document.hidden) check(); }, 30000);
    return () => {
      window.removeEventListener("focus", check);
      window.clearInterval(timer);
    };
  }, [investigations, tasks?.open, isEditing]);

  useEffect(() => {
    if (!investigations || (tasks.open && tasks.selectedTask) || loading || (!taskRevision && !tasks.requestEpoch)) return;
    let live = true;
    getDashboardWidgets([], productLine || undefined).then(({ my_tasks }) => {
      if (live) setData(previous => ({ ...previous, my_tasks }));
    }).catch(() => {
      if (live) setData(previous => ({ ...previous, my_tasks: previous.my_tasks?.filter(task => task.task_kind !== "agent_investigation") }));
    });
    return () => { live = false; };
  }, [investigations, tasks?.open, tasks?.selectedTask, tasks?.requestEpoch, taskRevision, productLine, loading]);

  useEffect(() => {
    setOtherTasks(undefined);
    setOtherTaskError(false);
    if (activeTaskView === "mine") return;
    let cancelled = false;
    getWorkbenchTaskView(activeTaskView, productLine || undefined, taskPage).then((records) => {
      if (!cancelled) setOtherTasks(records);
    }).catch(() => { if (!cancelled) setOtherTaskError(true); });
    return () => { cancelled = true; };
  }, [activeTaskView, factoryId, productLine, userId, refreshRevision, taskRevision, taskPage, tasks?.requestEpoch]);

  const handleEdit = () => {
    setEditLayout([...layout]);
    setIsEditing(true);
  };

  const saveLayout = async (action: "save" | "reset") => {
    if (!editLayout || pendingLayout) return;
    const reset = action === "reset";
    const next = reset ? filterLayoutByPermission(DEFAULT_LAYOUT.lg, canView) : editLayout.map(clampWidgetSize);
    setPendingLayout(action);
    try {
      await saveDashboardLayout({ lg: next });
    } catch {
      message.error(t(reset ? "messages.resetFailed" : "messages.saveFailed"));
      return;
    } finally {
      setPendingLayout(null);
    }

    // A failed refresh must not be reported as a failed write.
    setLayout(next);
    setEditLayout(reset ? next : null);
    setIsEditing(reset);
    message.success(t(reset ? "messages.resetSuccess" : "messages.saveSuccess"));
    setRefreshRevision(revision => revision + 1);
  };

  const handleCancel = () => {
    setEditLayout(null);
    setIsEditing(false);
  };

  const handleAddWidget = (type: string) => {
    if (!editLayout) return;
    const id =
      typeof crypto !== "undefined" && crypto.randomUUID
        ? crypto.randomUUID()
        : Math.random().toString(36).substring(2, 11);
    const newItem = createWidgetLayoutItem(type, id);
    setEditLayout([...editLayout, newItem]);
  };

  const handleRemoveWidget = (i: string) => {
    if (!editLayout) return;
    setEditLayout(editLayout.filter((w) => w.i !== i));
  };

  const currentLayout = useMemo(
    () => filterLayoutByPermission(isEditing && editLayout ? editLayout : layout, canView),
    [isEditing, editLayout, layout, canView],
  );

  const actions = isEditing ? (
    <Space wrap>
      <Button icon={<CheckOutlined />} type="primary" loading={pendingLayout === "save"} disabled={pendingLayout !== null} onClick={() => saveLayout("save")}>
        {t("actions.done", "完成")}
      </Button>
      <Button icon={<CloseOutlined />} disabled={pendingLayout !== null} onClick={handleCancel}>
        {tc("actions.cancel", "取消")}
      </Button>
      <Button icon={<RollbackOutlined />} loading={pendingLayout === "reset"} disabled={pendingLayout !== null} onClick={() => saveLayout("reset")}>
        {t("actions.resetDefault", "恢复默认")}
      </Button>
    </Space>
  ) : (
    <Space wrap>
      <Button icon={<ReloadOutlined />} onClick={() => setRefreshRevision((revision) => revision + 1)} loading={loading}>
        {tc("actions.refresh", "刷新")}
      </Button>
      {canEditDashboard && (
        <Button icon={<EditOutlined />} disabled={loading} onClick={handleEdit}>
          {t("actions.editLayout", "编辑布局")}
        </Button>
      )}
    </Space>
  );

  return (
    <PageShell
      title={t("page.title", "质量仪表盘")}
      subtitle={t("page.subtitle", "全局质量态势 · KPI · 预警 · 近期动态")}
      actions={actions}
      fullHeight
    >
      <div className={isEditing ? "dashboard-workspace dashboard-workspace--editing" : "dashboard-workspace"}>
        {isEditing && <WidgetLibraryPanel disabled={pendingLayout !== null} onAddWidget={handleAddWidget} />}
        <div
          className="dashboard-workspace__content"
          role={isEditing ? "region" : undefined}
          aria-label={isEditing ? t("actions.editLayout", "编辑布局") : undefined}
          tabIndex={isEditing ? 0 : undefined}
        >
          {!isEditing && <WorkbenchQualityData factoryId={factoryId} productLine={productLine} revision={refreshRevision} />}
          {!isEditing && (
            <section className="qf-card" aria-labelledby="workbench-personal-tasks">
              <div className="qf-card__header">
                <Space>
                  <h3 className="qf-card__title" id="workbench-personal-tasks">{t("tasks.personal", "我的任务")}</h3>
                  {activeTaskView === "mine" && mine && !loading && <Tag>{mine.length}</Tag>}
                </Space>
                {investigations && tasks.canStart && <StartInvestigation productLine={productLine} />}
              </div>
              <div className="qf-card__body">
              <div className="dashboard-task-views">
                <Segmented<"mine" | WorkbenchTaskView>
                  value={activeTaskView}
                  onChange={(selected) => { setTaskPage(1); setTaskView(selected); }}
                  options={[
                    { label: t("workbench.mine"), value: "mine" },
                    { label: t("workbench.shared"), value: "shared" },
                    ...(canApprove("dashboard") ? [{ label: t("workbench.team"), value: "team" as const }] : []),
                    { label: t("workbench.history"), value: "history" },
                  ]}
                />
              </div>
              {activeTaskView === "mine" ? <List dataSource={mine ?? []}
                locale={{ emptyText: t("workbench.noTasks") }} rowKey={task => task.task_kind ? task.task_id : task.scar_id} renderItem={task => (
                <List.Item>
                  {task.task_kind === "agent_investigation" ? <InvestigationRow task={task} onDenied={refreshTasks} /> : <Space wrap>
                    {task.task_kind === "quality_goal_follow_up" ? <>
                      <Button type="link" onClick={() => setQualityTask(task)}>{task.title}</Button>
                      {task.due_date}
                    </> : task.task_kind === "iqc_impact_review" ? <>
                      <Link to={task.record_url}>{task.inspection_no}</Link>
                      {t("tasks.iqcImpactReview")}
                    </> : !("scar_id" in task) ? <>
                      <Link to={task.record_url}>{task.title}</Link>
                      {task.due_date}
                      {task.reason}
                      {task.status === "overdue" && <Tag color="red">{tScar("issuance.overdue")}</Tag>}
                    </> : <>
                      <Link to={task.record_url}>{task.scar_no}</Link>
                      {tScar(`issuance.deadline_${task.stage}`)} {new Date(task.due_at).toLocaleString()}
                      {task.overdue && <Tag color="red">{tScar("issuance.overdue")}</Tag>}
                    </>}
                  </Space>}
                </List.Item>
              )} /> : otherTaskError ? <Empty description={t("workbench.unavailable")} /> : (
                <List dataSource={others ?? []} loading={!otherTasks} rowKey="task_id"
                  pagination={{ current: taskPage, pageSize: 20, total: otherTasks?.total,
                    hideOnSinglePage: true, showSizeChanger: false, simple: true, onChange: setTaskPage }}
                  locale={{ emptyText: t("workbench.noTasks") }} renderItem={(task) => (
                  <List.Item>
                    {task.task_kind === "agent_investigation" ? <InvestigationRow task={task} onDenied={refreshTasks} /> : <Space wrap>
                      {task.record_url ? <Link to={task.record_url}>{task.title}</Link> : <span>{task.title}</span>}
                      {task.source_record_no}
                      {task.due_date}
                      {task.next_action}
                      {task.due_state === "overdue" && <Tag color="red">{tScar("issuance.overdue")}</Tag>}
                    </Space>}
                  </List.Item>
                )} />
              )}
              </div>
            </section>
          )}
          {!isEditing && canSeeGroup && <WorkbenchGroupData factoryId={factoryId} productLine={productLine} revision={refreshRevision} />}
          {!isEditing && Boolean(data.quality_goals?.length) && (
            <DataCard title={t("tasks.goalResults", "目标实绩")}>
              <Button onClick={() => setShowQualityGoals((visible) => !visible)} aria-expanded={showQualityGoals}>
                {t("tasks.qualityGoals", "质量目标")}
              </Button>
              {showQualityGoals && data.quality_goals?.map((goal) => (
                <section key={goal.goal_id} aria-label={goal.name} style={{ marginTop: 12 }}>
                  <strong>{goal.name}</strong> · {goal.period}
                  <Descriptions size="small" column={{ xs: 1, sm: 2, md: 3 }}>
                    <Descriptions.Item label={t("tasks.target", "目标")}>{goal.target_value}</Descriptions.Item>
                    <Descriptions.Item label={t("tasks.actual", "实际")}>
                      {goal.actual_value == null ? "—" : `${goal.actual_value}${goal.unit}`}
                    </Descriptions.Item>
                    <Descriptions.Item label={t("tasks.gap", "差距")}>
                      {goal.gap == null ? "—" : goal.unit === "%" ? t("tasks.percentagePoints", "{{value}} 个百分点", {
                        value: Math.abs(Number(goal.gap)).toLocaleString(),
                      }) : `${Math.abs(Number(goal.gap)).toLocaleString()} ${goal.unit}`}
                    </Descriptions.Item>
                  </Descriptions>
                </section>
              ))}
            </DataCard>
          )}
          {!isEditing && canStartDemoFmea && (
            <DataCard title={t("demoFmea.title")}>
              <Space wrap>
                <span>{t("demoFmea.description")}</span>
                <Link to="/fmea" state={{ startDemoFmea: true }}>{t("demoFmea.action")}</Link>
              </Space>
            </DataCard>
          )}
          {/* Keep the 12-column editing canvas scrollable without shrinking the widget library. */}
          <div style={{ minWidth: isEditing ? 1200 : 0 }}>
            <DashboardGrid
              layout={currentLayout}
              data={data}
              loading={loading}
              isEditing={isEditing && !pendingLayout}
              onLayoutChange={(newLayout) => {
                if (isEditing && !pendingLayout) setEditLayout(newLayout);
              }}
              onRemoveWidget={handleRemoveWidget}
              onRetry={() => setRefreshRevision((revision) => revision + 1)}
            />
          </div>
        </div>
      </div>
      <Modal title={t("tasks.goalFollowUp", "目标跟进")} open={Boolean(qualityTask)} onCancel={() => setQualityTask(undefined)} footer={null}>
        {qualityTask && (
          <>
            <Descriptions column={1} size="small" bordered>
              <Descriptions.Item label={t("tasks.qualityGoals", "质量目标")}>{qualityTask.title}</Descriptions.Item>
              <Descriptions.Item label={t("tasks.period", "统计周期")}>{qualityTask.period}</Descriptions.Item>
              <Descriptions.Item label={t("tasks.deadline", "截止期限")}>{qualityTask.due_date}</Descriptions.Item>
              <Descriptions.Item label={t("tasks.result", "结果")}>
                {qualityTask.kind === "complete_data" ? t("tasks.waitingForEvidence", "数据待确认") : t("tasks.notAchieved", "未达标")}
              </Descriptions.Item>
            </Descriptions>
            <Link to={qualityTask.detail_url}>{t("tasks.openGoal", "打开质量目标")}</Link>
          </>
        )}
      </Modal>
    </PageShell>
  );
}
