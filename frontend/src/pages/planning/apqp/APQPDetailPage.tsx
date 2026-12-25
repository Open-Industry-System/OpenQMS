import { useEffect, useState } from "react";
import type { ReactNode } from "react";
import { useParams, useNavigate } from "react-router-dom";
import { Alert, Button, Checkbox, Space, Descriptions, Input, Modal, message, Spin, Steps, Timeline } from "antd";
import { DownloadOutlined, EditOutlined } from "@ant-design/icons";
import { isAxiosError } from "axios";
import { useTranslation } from "react-i18next";
import { formatDateTime } from "../../../utils/dateTime";
import { downloadAPQPReport, getAPQPProject, updateAPQPProject, transitionAPQPProject } from "../../../api/apqp";
import type { APQPGateTransition, APQPProject, APQPProjectUpdate } from "../../../types";
import { useAuthStore } from "../../../store/authStore";
import { usePermission } from "../../../hooks/usePermission";
import PageShell from "../../../components/design/PageShell";
import DataCard from "../../../components/design/DataCard";
import StatusBadge from "../../../components/design/StatusBadge";
import APQPConditionalReview from "./APQPConditionalReview";

const PLANNING_FIELDS = [
  ["customer_requirements", "customerRequirements"], ["quality_target", "qualityTarget"],
  ["delivery_target", "deliveryTarget"], ["feasibility", "feasibility"],
  ["special_characteristic_source", "specialCharacteristicSource"], ["initial_bom", "initialBom"],
  ["initial_flow", "initialFlow"], ["risk_owner", "riskOwner"], ["supplier_risk", "supplierRisk"],
] as const;

const GATE_ZERO_FIELDS = [
  ["concept", "gateConcept"], ["resources", "gateResources"], ["capacity", "gateCapacity"], ["risk_review", "gateRisk"],
] as const;

function useAPQPDetailLabels(t: (key: string) => string) {
  const phaseNames: Record<number, string> = {
    1: t("phase.1"),
    2: t("phase.2"),
    3: t("phase.3"),
    4: t("phase.4"),
    5: t("phase.5"),
  };

  const projectStatusLabels: Record<string, string> = {
    active: t("projectStatus.active"),
    completed: t("projectStatus.completed"),
    cancelled: t("projectStatus.cancelled"),
  };

  const phaseStatusLabel = (status: string) => {
    if (status === "pending_approval") return t("phaseStatus.pendingApproval");
    if (status === "in_progress") return t("phaseStatus.inProgress");
    if (status === "completed") return t("phaseStatus.completed");
    return status;
  };

  return { phaseNames, projectStatusLabels, phaseStatusLabel };
}

const projectStatusVariant = (s: string): string => {
  if (s === "completed") return "success";
  if (s === "active") return "warning";
  return "info";
};

const phaseStatusVariant = (s: string): string => {
  if (s === "pending_approval") return "warning";
  if (s === "completed") return "success";
  return "info";
};

export default function APQPDetailPage() {
  const { t } = useTranslation("apqp");
  const { t: tc } = useTranslation("common");
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const user = useAuthStore((s) => s.user);
  const { canEdit, canApprove, canView, isAdmin } = usePermission();
  const [project, setProject] = useState<APQPProject | null>(null);
  const [loading, setLoading] = useState(true);
  const [editOpen, setEditOpen] = useState(false);
  const [editForm, setEditForm] = useState<Record<string, string>>({});
  const [checklistVersion, setChecklistVersion] = useState("");
  const [gateZeroRequired, setGateZeroRequired] = useState(false);
  const [gateZeroDraft, setGateZeroDraft] = useState<Record<string, string>>({});
  const [planningEvidence, setPlanningEvidence] = useState<Record<string, unknown>>({});
  const [gateComment, setGateComment] = useState("");
  const [error, setError] = useState("");
  const [transitionBusy, setTransitionBusy] = useState(false);
  const [conditionalOpen, setConditionalOpen] = useState(false);

  const { phaseNames, projectStatusLabels, phaseStatusLabel } = useAPQPDetailLabels(t);

  const load = async () => {
    if (!id) return;
    setLoading(true);
    try {
      const data = await getAPQPProject(id);
      setProject(data);
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { load(); // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);

  const errorMessage = (failure: unknown) => {
    const detail = isAxiosError(failure) ? failure.response?.data?.detail : undefined;
    return typeof detail === "string" ? detail : t("workflow.operationFailed");
  };

  const handleTransition = async (data: APQPGateTransition): Promise<boolean> => {
    if (!id || !project || transitionBusy) return false;
    const review = (project.gate_history ?? []).slice().reverse().find((entry) =>
      entry.phase === project.current_phase && entry.action === "submit");
    const reviewToken = project.phase_status === "pending_approval" ? review?.review_id || review?.timestamp : undefined;
    setTransitionBusy(true);
    setError("");
    try {
      const updated = await transitionAPQPProject(id, data, project.factory_id, reviewToken);
      setProject(updated);
      message.success(t("message.operationSuccess"));
      setGateComment("");
      return true;
    } catch (failure) {
      setError(errorMessage(failure));
      return false;
    } finally {
      setTransitionBusy(false);
    }
  };

  const handleEdit = async () => {
    if (!id || !project) return;
    const nullableFields = ["dfmea_id", "pfmea_id", "control_plan_id", "ppap_submission_id", "customer_name", "description",
      "part_no", "drawing_revision", "manufacturing_site", "customer_requirement_version"];
    const payload: APQPProjectUpdate = {};
    for (const [k, v] of Object.entries(editForm)) {
      (payload as Record<string, string | null>)[k] = nullableFields.includes(k) ? (v || null) : v;
    }
    if (project.current_phase === 1) {
      payload.checklist = checklistVersion.trim() ? { ...project.checklist, version: checklistVersion.trim() } : null;
      payload.stage_evidence = planningEvidence;
      if (project.gate_zero?.status !== "approved") {
        payload.gate_zero_required = gateZeroRequired;
        const fields = gateZeroRequired ? GATE_ZERO_FIELDS : [["reason", "gateReason"], ["basis", "gateBasis"]] as const;
        payload.gate_zero = Object.fromEntries(fields.map(([key]) => [key, gateZeroDraft[key]?.trim() || ""]));
        payload.gate_zero.status = gateZeroRequired ? "pending" : "not_applicable";
      }
    }
    try {
      setProject(await updateAPQPProject(id, payload));
      message.success(t("message.updateSuccess"));
      setEditOpen(false);
    } catch (failure) {
      message.error(errorMessage(failure));
    }
  };

  if (loading) {
    return <div style={{ textAlign: "center", padding: 100 }}><Spin size="large" /></div>;
  }
  if (!project) return <Alert type="error" message={error || t("workflow.operationFailed")} />;
  const assignedReviewers = project.team_members?.filter((member) => member.user_id
    && ["quality_approver", "质量负责人", "阶段评审负责人"].includes(member.role)) ?? [];
  const canReview = canApprove("planning") && (isAdmin || assignedReviewers.length === 0
    || assignedReviewers.some((member) => member.user_id === user?.user_id));

  const stepItems = [1, 2, 3, 4, 5].map((phase) => {
    const completedAt = (project as unknown as Record<string, string | null>)[`phase_${phase}_completed_at`];
    let status: "wait" | "process" | "finish" | "error" = "wait";
    let description = "";

    if (completedAt) {
      status = "finish";
      description = completedAt.slice(0, 10);
    } else if (project.current_phase === phase) {
      status = project.phase_status === "pending_approval" ? "error" : "process";
      description = phaseStatusLabel(project.phase_status || "");
    }

    return {
      title: t("phase.phaseN", { phase }),
      subTitle: phaseNames[phase],
      status,
      description,
    };
  });

  const actionButtons = (): ReactNode[] => {
    if (project.project_status !== "active") return [];
    const btns: ReactNode[] = [];
    if (project.phase_status === "in_progress" && canEdit('planning')) {
      btns.push(
        <Button key="submit" type="primary" loading={transitionBusy} onClick={() => handleTransition({ action: "submit_gate" })}>
          {t("action.submitForApproval")}
        </Button>
      );
    }
    if (project.current_phase === 1 && project.phase_status === "in_progress" && canReview
      && project.gate_zero_required && project.gate_zero?.status !== "approved") {
      btns.push(<Button key="gate-zero" disabled={transitionBusy || !gateComment.trim()}
        onClick={() => handleTransition({ action: "approve_gate_zero", comments: gateComment })}>{t("workflow.approveGateZero")}</Button>);
    }
    if (project.phase_status === "pending_approval") {
      if (canReview) {
        btns.push(
          <Button key="approve" type="primary" disabled={transitionBusy} onClick={() => handleTransition({ action: "approve_gate", comments: gateComment })}>
            {t("action.approveGate")}
          </Button>
        );
        btns.push(
          <Button key="reject" danger disabled={transitionBusy || !gateComment.trim()} onClick={() => handleTransition({ action: "reject_gate", comments: gateComment })}>
            {t("action.rejectGate")}
          </Button>
        );
        btns.push(<Button key="conditional" disabled={transitionBusy} onClick={() => setConditionalOpen(true)}>{t("workflow.conditional")}</Button>);
      }
    }
    if (isAdmin && project.project_status === "active") {
      btns.push(
        <Button key="cancel" danger disabled={transitionBusy || !gateComment.trim()} onClick={() => handleTransition({ action: "cancel", comments: gateComment })}>
          {t("action.cancelProject")}
        </Button>
      );
    }
    return btns;
  };

  return (
    <PageShell
      title={
        <Space size={12}>
          <span>{project.project_code}</span>
          <span>{project.project_name}</span>
          <StatusBadge status={projectStatusVariant(project.project_status)}>
            {projectStatusLabels[project.project_status]}
          </StatusBadge>
        </Space>
      }
      subtitle={t("pageTitle.apqpProjectDetail")}
      actions={
        <Space wrap>
          <Button icon={<DownloadOutlined />} onClick={() => downloadAPQPReport(project).catch((failure) => message.error(errorMessage(failure)))}>
            {t("workflow.downloadReport")}
          </Button>
          {canEdit("planning") && project.project_status === "active" && project.phase_status === "in_progress" && (
          <Button icon={<EditOutlined />} onClick={() => {
            setEditForm({
              project_name: project.project_name,
              product_name: project.product_name,
              customer_name: project.customer_name || "",
              description: project.description || "",
              dfmea_id: project.dfmea_id || "",
              pfmea_id: project.pfmea_id || "",
              control_plan_id: project.control_plan_id || "",
              ppap_submission_id: project.ppap_submission_id || "",
              part_no: project.part_no || "",
              drawing_revision: project.drawing_revision || "",
              manufacturing_site: project.manufacturing_site || "",
              customer_requirement_version: project.customer_requirement_version || "",
            });
            setChecklistVersion(project.checklist?.version || "");
            setGateZeroRequired(project.gate_zero_required ?? false);
            setGateZeroDraft(project.gate_zero || {});
            setPlanningEvidence(project.stage_evidence || {});
            setEditOpen(true);
          }}>
            {tc("actions.edit")}
          </Button>
          )}
        </Space>
      }
    >
      {/* Project Info */}
      <DataCard title={t("card.projectInfo")} style={{ marginBottom: 16 }}>
        <Descriptions column={{ xs: 1, sm: 1, md: 1, lg: 2, xl: 2, xxl: 2 }} bordered size="small">
          <Descriptions.Item label={t("label.projectCode")}>{project.project_code}</Descriptions.Item>
          <Descriptions.Item label={t("label.projectName")}>{project.project_name}</Descriptions.Item>
          <Descriptions.Item label={t("label.product")}>{project.product_name}</Descriptions.Item>
          <Descriptions.Item label={t("label.productLine")}>{project.product_line_code}</Descriptions.Item>
          <Descriptions.Item label={t("label.customer")}>{project.customer_name || "-"}</Descriptions.Item>
          <Descriptions.Item label={t("workflow.partNo")}>{project.part_no || "-"}</Descriptions.Item>
          <Descriptions.Item label={t("workflow.drawingRevision")}>{project.drawing_revision || "-"}</Descriptions.Item>
          <Descriptions.Item label={t("workflow.site")}>{project.manufacturing_site || "-"}</Descriptions.Item>
          <Descriptions.Item label={t("workflow.requirementsVersion")}>{project.customer_requirement_version || "-"}</Descriptions.Item>
          {project.checklist?.version && <Descriptions.Item label={t("workflow.checklist")}>{project.checklist.version}</Descriptions.Item>}
          {project.gate_zero_required != null && (
            <Descriptions.Item label={t("workflow.gateZero")}>
              {!project.gate_zero_required ? t("workflow.notApplicable")
                : project.gate_zero?.status === "approved" ? t("action.gateApproved") : t("phaseStatus.pendingApproval")}
            </Descriptions.Item>
          )}
          <Descriptions.Item label={t("label.targetSOP")}>{project.target_sop_date || "-"}</Descriptions.Item>
          <Descriptions.Item label={t("label.createdBy")}>{project.created_by_name}</Descriptions.Item>
          <Descriptions.Item label={t("label.createdAt")}>{project.created_at ? formatDateTime(project.created_at) : "-"}</Descriptions.Item>
          <Descriptions.Item label={t("label.description")} span={{ xs: 1, sm: 1, md: 1, lg: 2 }}>{project.description || "-"}</Descriptions.Item>
        </Descriptions>
      </DataCard>

      {/* Phase Progress */}
      <DataCard title={t("card.phaseProgress")} style={{ marginBottom: 16 }}>
        <Steps items={stepItems} current={project.current_phase - 1} status={project.phase_status === "pending_approval" ? "error" : undefined} />
      </DataCard>

      {/* Current Phase Actions */}
      {project.project_status === "active" && (
        <DataCard title={t("card.phaseActions")} style={{ marginBottom: 16 }}>
          <Descriptions column={1} bordered size="small">
            <Descriptions.Item label={t("label.currentPhase")}>
              <StatusBadge status="info">{t("phase.phaseNName", { phase: project.current_phase, name: phaseNames[project.current_phase] })}</StatusBadge>
            </Descriptions.Item>
            <Descriptions.Item label={t("label.phaseStatus")}>
              <StatusBadge status={phaseStatusVariant(project.phase_status || "")}>
                {project.phase_status === "pending_approval" ? t("phaseStatus.pendingApproval") : t("phaseStatus.inProgress")}
              </StatusBadge>
            </Descriptions.Item>
          </Descriptions>
          {error && <Alert style={{ marginTop: 12 }} type="error" message={error} />}
          <div style={{ marginTop: 12 }}>
            <Input.TextArea
              rows={3}
              value={gateComment}
              onChange={(e) => setGateComment(e.target.value)}
              placeholder={t("label.gateComment")}
              style={{ marginBottom: 8 }}
            />
            <Space wrap>{actionButtons()}</Space>
          </div>
        </DataCard>
      )}

      {project.review_conditions?.length > 0 && (
        <DataCard title={t("workflow.conditions")} style={{ marginBottom: 16 }}>
          <Timeline items={project.review_conditions.map((condition) => ({
            color: condition.status === "closed" ? "green" : condition.status === "overdue" ? "red" : "blue",
            children: <div>
              <strong>{condition.name}</strong> · {condition.owner_name || condition.owner_id} · {formatDateTime(condition.due_at)}
              <div>{condition.allowed_work.join("、")} · {condition.verification_evidence}</div>
              {canReview && condition.phase === project.current_phase && condition.status !== "closed" && project.project_status === "active" && (
                <Button size="small" disabled={transitionBusy || !gateComment.trim()} onClick={() => handleTransition({
                  action: "resolve_condition", comments: gateComment, condition_id: condition.condition_id,
                })}>{t("workflow.resolveCondition")}</Button>
              )}
            </div>,
          }))} />
        </DataCard>
      )}

      <APQPConditionalReview project={project} open={conditionalOpen} busy={transitionBusy}
        onClose={() => setConditionalOpen(false)} onSave={(condition) => handleTransition({
          action: "approve_gate", comments: gateComment, decision: "conditional", review_conditions: [condition],
        })} />

      {/* Cross-module Links */}
      <DataCard title={t("card.deliverables")} style={{ marginBottom: 16 }}>
        <Descriptions column={1} bordered size="small">
          <Descriptions.Item label={t("label.dfmeaPhase2")}>
            {project.dfmea_id && canView("fmea") ? (
              <Space>
                <span>{project.dfmea_document_no || project.dfmea_id}</span>
                <Button size="small" type="link" onClick={() => navigate(`/fmea/${project.dfmea_id}`)}>{tc("actions.view")}</Button>
              </Space>
            ) : <span style={{ color: "#999" }}>{t("label.notLinked")}</span>}
          </Descriptions.Item>
          <Descriptions.Item label={t("label.pfmeaPhase3")}>
            {project.pfmea_id && canView("fmea") ? (
              <Space>
                <span>{project.pfmea_document_no || project.pfmea_id}</span>
                <Button size="small" type="link" onClick={() => navigate(`/fmea/${project.pfmea_id}`)}>{tc("actions.view")}</Button>
              </Space>
            ) : <span style={{ color: "#999" }}>{t("label.notLinked")}</span>}
          </Descriptions.Item>
          <Descriptions.Item label={t("label.controlPlanPhase3")}>
            {project.control_plan_id && canView("fmea") ? (
              <Space>
                <span>{project.control_plan_document_no || project.control_plan_id}</span>
                <Button size="small" type="link" onClick={() => navigate(`/control-plans/${project.control_plan_id}`)}>{tc("actions.view")}</Button>
              </Space>
            ) : <span style={{ color: "#999" }}>{t("label.notLinked")}</span>}
          </Descriptions.Item>
          <Descriptions.Item label={t("label.ppapPhase4")}>
            {project.ppap_submission_id && canView("ppap") ? (
              <Space>
                <span>{project.ppap_submission_part_no} — {project.ppap_submission_part_name}</span>
              </Space>
            ) : <span style={{ color: "#999" }}>{t("label.notLinked")}</span>}
          </Descriptions.Item>
        </Descriptions>
      </DataCard>

      {/* Phase Timeline */}
      <DataCard title={t("card.phaseTimeline")} style={{ marginBottom: 16 }}>
        <Timeline
          items={[1, 2, 3, 4, 5].map((phase) => {
            const completedAt = (project as unknown as Record<string, string | null>)[`phase_${phase}_completed_at`];
            return {
              color: completedAt ? "green" : project.current_phase === phase ? "blue" : "gray",
              children: (
                <div>
                  <strong>{t("phase.phaseNName", { phase, name: phaseNames[phase] })}</strong>
                  <div style={{ color: "#999", fontSize: 12 }}>{completedAt || t("message.notCompleted")}</div>
                </div>
              ),
            };
          })}
        />
      </DataCard>

      {/* Gate History */}
      {project.gate_history && project.gate_history.length > 0 && (
        <DataCard title={t("card.gateHistory")}>
          <Timeline
            items={project.gate_history.map((entry) => ({
              color: entry.action === "approve" ? "green" : entry.action === "reject" ? "red" : "blue",
              children: (
                <div>
                  <strong>
                    {t("phase.phaseN", { phase: entry.phase })} — {({
                      approve: t("action.gateApproved"), reject: t("action.gateRejected"), submit: t("action.gateSubmitted"),
                      conditional: t("workflow.conditional"), approve_gate_zero: t("workflow.approveGateZero"),
                      resolve_condition: t("workflow.resolveCondition"), cancel: t("action.cancelProject"),
                    })[entry.action] || entry.action}
                  </strong>
                  <span style={{ marginLeft: 8, color: "#999", fontSize: 12 }}>
                    by {entry.user_name} · {entry.timestamp ? formatDateTime(entry.timestamp) : ""}
                  </span>
                  {entry.comments && (
                    <div style={{ color: "var(--qf-text-secondary)", fontSize: 13, marginTop: 4 }}>
                      {entry.comments}
                    </div>
                  )}
                  {entry.references?.length ? <div>{entry.references.join("、")}</div> : null}
                </div>
              ),
            }))}
          />
        </DataCard>
      )}

      {/* Edit Modal */}
      <Modal
        title={t("pageTitle.editProject")}
        open={editOpen}
        onCancel={() => setEditOpen(false)}
        onOk={handleEdit}
        width={640}
      >
        <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          <div>
            <label>{t("form.projectName")}</label>
            <Input value={editForm.project_name} onChange={(e) => setEditForm({ ...editForm, project_name: e.target.value })} />
          </div>
          <div>
            <label>{t("form.productName")}</label>
            <Input value={editForm.product_name} onChange={(e) => setEditForm({ ...editForm, product_name: e.target.value })} />
          </div>
          <div>
            <label>{t("form.customerName")}</label>
            <Input value={editForm.customer_name} onChange={(e) => setEditForm({ ...editForm, customer_name: e.target.value })} />
          </div>
          <div>
            <label>{t("form.description")}</label>
            <Input.TextArea rows={3} value={editForm.description} onChange={(e) => setEditForm({ ...editForm, description: e.target.value })} />
          </div>
          {([
            ["part_no", "partNo"], ["drawing_revision", "drawingRevision"], ["manufacturing_site", "site"],
            ["customer_requirement_version", "requirementsVersion"],
          ] as const).map(([field, label]) => (
            <label key={field}>{t(`workflow.${label}`)}
              <Input value={editForm[field]} onChange={(event) => setEditForm({ ...editForm, [field]: event.target.value })} />
            </label>
          ))}
          {project.current_phase === 1 && (
            <>
              <label>{t("workflow.checklist")}<Input value={checklistVersion} onChange={(event) => setChecklistVersion(event.target.value)} /></label>
              {project.gate_zero?.status !== "approved" && (
                <>
                  <Checkbox checked={gateZeroRequired} onChange={(event) => setGateZeroRequired(event.target.checked)}>
                    {t("workflow.requiresGateZero")}
                  </Checkbox>
                  {(gateZeroRequired ? GATE_ZERO_FIELDS : [["reason", "gateReason"], ["basis", "gateBasis"]] as const).map(([key, label]) => (
                    <label key={key}>{t(`workflow.${label}`)}
                      <Input value={gateZeroDraft[key] || ""}
                        onChange={(event) => setGateZeroDraft({ ...gateZeroDraft, [key]: event.target.value })} />
                    </label>
                  ))}
                </>
              )}
              <strong>{t("workflow.planningEvidence")}</strong>
              {PLANNING_FIELDS.map(([key, label]) => (
                <label key={key}>{t(`workflow.${label}`)}
                  <Input value={typeof planningEvidence[key] === "string" ? planningEvidence[key] : ""}
                    onChange={(event) => setPlanningEvidence({ ...planningEvidence, [key]: event.target.value })} />
                </label>
              ))}
            </>
          )}
          <div>
            <label>DFMEA ID</label>
            <Input value={editForm.dfmea_id} onChange={(e) => setEditForm({ ...editForm, dfmea_id: e.target.value })} />
          </div>
          <div>
            <label>PFMEA ID</label>
            <Input value={editForm.pfmea_id} onChange={(e) => setEditForm({ ...editForm, pfmea_id: e.target.value })} />
          </div>
          <div>
            <label>{t("form.controlPlan")} ID</label>
            <Input value={editForm.control_plan_id} onChange={(e) => setEditForm({ ...editForm, control_plan_id: e.target.value })} />
          </div>
          <div>
            <label>PPAP ID</label>
            <Input value={editForm.ppap_submission_id} onChange={(e) => setEditForm({ ...editForm, ppap_submission_id: e.target.value })} />
          </div>
        </div>
      </Modal>
    </PageShell>
  );
}
