import { useEffect, useState, useRef, useMemo, useCallback } from "react";
import { useParams, useNavigate, useLocation } from "react-router-dom";
import {
  Alert, Button, Space, Tag, Typography, Steps, Form, Input,
  Select, App, Spin, Empty, Row, Col, Table, Divider, Modal, DatePicker,
} from "antd";
import { ArrowLeftOutlined, ArrowRightOutlined, LinkOutlined, PlusOutlined, DeleteOutlined, UndoOutlined, CheckOutlined, FileExcelOutlined, FilePptOutlined, ReloadOutlined } from "@ant-design/icons";
import { useTranslation } from "react-i18next";
import { formatDateTime } from "../../utils/dateTime";
import {
  getCAPA, updateCAPA, advanceCAPA, linkFMEA, generatePpt, getPptExportReviewReport,
  triggerScar, sinkKnowledge, formatCapaAdvanceError, confirmRepeat, listCapaSupplierOptions,
  decideLateralDiffusion, rerunLateralDiffusion, downloadCapaEvidence, listCapaParticipants,
  type CapaParticipant,
} from "../../api/capa";
import { findCapaKnowledgeEntry } from "../../api/knowledge";
import { getAIDraftCapabilities } from "../../api/capaDraft";
import { listFMEAs } from "../../api/fmea";
import RelatedFMEALink from "../../components/cross-links/RelatedFMEALink";
import CapaOutcomeReviewPanel from "../../components/capa/CapaOutcomeReviewPanel";
import { useCapaViewRequests, useCapaCredentialIdentity } from "../../components/capa/useCapaViewRequests";
import type { CapaOutcomeReview } from "../../types/capaOutcomeReview";
import D4RecPanel from "../../components/capa/D4RecPanel";
import D4VerificationCard from "../../components/capa/D4VerificationCard";
import D4TextRedactionPreview from "../../components/capa/D4TextRedactionPreview";
import R6ReportAssistant, { R6SuggestionHistory } from '../../components/capa/R6ReportAssistant';
import CapaLocalClosure from '../../components/capa/CapaLocalClosure';
import D5CorrectionField from "../../components/capa/D5CorrectionField";
import D5RecPanel from "../../components/capa/D5RecPanel";
import D5CorrectiveActions from "../../components/capa/D5CorrectiveActions";
import D6EffectivenessVerifications from "../../components/capa/D6EffectivenessVerifications";
import CapaProblemFactPanel from "../../components/capa/CapaProblemFactPanel";
import D7RecPanel, { type D7UnconfirmedItem } from "../../components/capa/D7RecPanel";
import D3ContainmentPanel from "../../components/capa/D3ContainmentPanel";
import DocGatePanel from "../../components/capa/DocGatePanel";
import SupplierRiskInputCard from "../../components/capa/SupplierRiskInputCard";
import LateralDiffusionModal from "../../components/capa/LateralDiffusionModal";
import LateralDiffusionCard from "../../components/capa/LateralDiffusionCard";
import ManualLateralAssessmentModal from "../../components/capa/ManualLateralAssessmentModal";
import AIDraftButton from "../../components/capa/AIDraftButton";
import AIDraftPreview from "../../components/capa/AIDraftPreview";
import { useAIDraft } from "../../components/capa/useAIDraft";
import type {
  CAPAReport, FMEADocument, DraftFormat, LessonsLearnedResponse, Supplier,
  KnowledgeEntrySummary,
} from "../../types";
import LessonsLearnedModal from "../../components/lessons/LessonsLearnedModal";
import { getCAPALessons } from "../../api/lessonsLearned";
import axios from "axios";
import { useAuthStore } from "../../store/authStore";
import { usePermission } from "../../hooks/usePermission";
import { useAgentTaskContext } from "../../components/agent/AgentTaskContext";
import { PageShell, StatusBadge, DataCard } from "../../components/design";

const { Title, Text } = Typography;
const { TextArea } = Input;

const stepIndex: Record<string, number> = {
  D1_TEAM: 0, D2_DESCRIPTION: 1, D3_INTERIM: 2, D4_ROOT_CAUSE: 3,
  D5_CORRECTION: 4, D6_VERIFICATION: 5,
  D7_PREVENTION: 6, D7_COMPLETED: 6,        // 折叠到 D7 主步骤
  D8_GATE_PENDING: 7, D8_APPROVAL_PENDING: 7, D8_CLOSURE: 7, ARCHIVED: 7,  // 折叠到 D8 主步骤
};

// 子状态标记：status → i18n key（在 useMemo 内用 t() 解析，确保 en-US 正确翻译，不硬编码中文）
const stepSubLabelKey: Record<string, string> = {
  D7_COMPLETED: "status.D7_COMPLETED",
  D8_GATE_PENDING: "status.D8_GATE_PENDING",
  D8_APPROVAL_PENDING: "status.D8_APPROVAL_PENDING",
  ARCHIVED: "status.ARCHIVED",
};

const severityMap: Record<string, string> = {
  致命: "fatal",
  严重: "error",
  一般: "warning",
  轻微: "info",
};

function laterEntryPhase(a: CAPAReport["entry_phase"], b: CAPAReport["entry_phase"]) {
  const order = { legacy: 0, draining: 1, switched: 2 } as const;
  return order[a ?? "legacy"] >= order[b ?? "legacy"] ? (a ?? "legacy") : (b ?? "legacy");
}

export default function CAPADetailPage() {
  const { id } = useParams<{ id: string }>();
  const location = useLocation();
  const credential = useCapaCredentialIdentity();
  const identity = JSON.stringify([credential.identity, id, location.key]);
  return <CAPADetailView key={identity} credentialIdentity={identity} credentialsCurrent={credential.current} />;
}

function CAPADetailView({ credentialIdentity, credentialsCurrent }: { credentialIdentity: string; credentialsCurrent: () => boolean }) {
  const requests = useCapaViewRequests(credentialIdentity, credentialsCurrent);
  const { t } = useTranslation("capa");
  const { t: tc } = useTranslation("common");
  const { message } = App.useApp();
  const agentTasks = useAgentTaskContext();
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const [capa, setCapaState] = useState<CAPAReport | null>(null);
  const currentCapa = useRef(capa);
  currentCapa.current = capa;
  const [manualConflict, setManualConflict] = useState<{ field: string; input: unknown; current: CAPAReport } | null>(null);
  const [conflictBusy, setConflictBusy] = useState(false);
  const [observedEntryPhase, setObservedEntryPhase] = useState<CAPAReport["entry_phase"]>();
  const observeEntryPhase = useCallback((phase: CAPAReport["entry_phase"]) => {
    setObservedEntryPhase(previous => laterEntryPhase(previous, phase));
  }, []);
  const setCapa = useCallback((value: React.SetStateAction<CAPAReport | null>) => {
    if (typeof value !== "function" && value) observeEntryPhase(value.entry_phase);
    setCapaState(value);
  }, [observeEntryPhase]);
  const entryPhase = laterEntryPhase(observedEntryPhase, capa?.entry_phase);
  const [loading, setLoading] = useState(true);
  const [d5MeasuresRevision, setD5MeasuresRevision] = useState(0);
  const [_saving, setSaving] = useState(false);
  const [fmeas, setFmeas] = useState<FMEADocument[]>([]);
  const [linkModal, setLinkModal] = useState(false);
  const [scarModalOpen, setScarModalOpen] = useState(false);
  const [scarSubmitting, setScarSubmitting] = useState(false);
  const [suppliers, setSuppliers] = useState<Array<{ supplier_id: string; supplier_no: string; name: string }>>([]);
  const supplierSearchSeq = useRef(0);
  const [supplierLocked, setSupplierLocked] = useState(false);
  const [scarForm] = Form.useForm();

  const _user = useAuthStore((s) => s.user);
  const { canEdit, canApprove, canCreate } = usePermission();

  const [localData, setLocalData] = useState<Record<string, any>>({});
  const [newMemberName, setNewMemberName] = useState("");
  const [newMemberUser, setNewMemberUser] = useState<string>();
  const [capaParticipants, setCapaParticipants] = useState<CapaParticipant[]>([]);
  const [newMemberRole, setNewMemberRole] = useState("quality_engineer");

  const location = useLocation();
  const [lessonsModalOpen, setLessonsModalOpen] = useState(false);
  const [lessonsLoading, setLessonsLoading] = useState(false);
  const [lessonsData, setLessonsData] = useState<LessonsLearnedResponse | null>(null);
  const lessonsShownRef = useRef(false);

  const localClosureOwner=useMemo(()=>({}),[id,credentialIdentity,capa?.status]);
  const localClosureOwnerRef=useRef(localClosureOwner);localClosureOwnerRef.current=localClosureOwner;
  const [localClosureClassification,setLocalClosureClassification]=useState<{owner:object;value:boolean|null}|null>(null);
  const localClosureEligible=localClosureClassification?.owner===localClosureOwner?localClosureClassification.value:null;
  const localClosureEligibilityRef=useRef(localClosureEligible);localClosureEligibilityRef.current=localClosureEligible;
  const onLocalClosureEligibility=useCallback((value:boolean|null)=>{
    if(localClosureOwnerRef.current!==localClosureOwner)return;
    localClosureEligibilityRef.current=value;
    if(value!==false){d7SkipIntentRef.current=null;setD7SkipIntent(null);setD7SkipDialogOpen(false);setD7SkipReasons({});}
    setLocalClosureClassification({owner:localClosureOwner,value});
  },[localClosureOwner]);
  const [pptLoading, setPptLoading] = useState(false);
  const [evidenceLoading, setEvidenceLoading] = useState(false);
  useEffect(() => { if (!capa) setEvidenceLoading(false); }, [capa]);
  const [reviewReport, setReviewReport] = useState<any>(null);

  const [knowledgeEntry, setKnowledgeEntry] = useState<KnowledgeEntrySummary | null>(null);
  const [knowledgeLoading, setKnowledgeLoading] = useState(false);
  const [knowledgeResinking, setKnowledgeResinking] = useState(false);
  const [knowledgeError, setKnowledgeError] = useState<string | null>(null);
  const [knowledgeLoadError, setKnowledgeLoadError] = useState<string | null>(null);
  const [lateralModalOpen, setLateralModalOpen] = useState(false);
  const [manualLateralOpen, setManualLateralOpen] = useState(false);
  const [closureConclusion, setClosureConclusion] = useState("");
  const [lateralLoading, setLateralLoading] = useState(false);
  const [lateralRerunLoading, setLateralRerunLoading] = useState(false);

  const stepItems = useMemo(() => {
    const subLabelKey = capa?.status ? stepSubLabelKey[capa.status] : undefined;
    const subLabel = subLabelKey ? t(subLabelKey) : undefined;
    return [
      { title: t("steps.d1", "D1 团队组建") },
      { title: t("steps.d2", "D2 问题描述") },
      { title: t("steps.d3", "D3 临时措施") },
      { title: t("steps.d4", "D4 根因分析") },
      { title: t("steps.d5", "D5 永久措施") },
      { title: t("steps.d6", "D6 实施验证") },
      {
        title: t("steps.d7", "D7 预防复发"),
        // D7 主步骤副标：仅 D7_COMPLETED 时显示
        description: capa?.status === "D7_COMPLETED" ? subLabel : undefined,
      },
      {
        title: t("steps.d8", "D8 关闭"),
        // D8 主步骤副标：D8_GATE_PENDING/D8_APPROVAL_PENDING/ARCHIVED 时显示
        description: ["D8_GATE_PENDING", "D8_APPROVAL_PENDING", "ARCHIVED"].includes(capa?.status ?? "")
          ? subLabel : undefined,
        // ARCHIVED 时整步标 finish（已完成）
        status: capa?.status === "ARCHIVED" ? "finish" as const : undefined,
      },
    ];
  }, [t, capa?.status]);

  const roleOptions = [
    { value: "owner", label: t("team.roles.owner", "负责人") },
    { value: "quality_engineer", label: t("team.roles.quality_engineer", "质量工程师") },
    { value: "process_engineer", label: t("team.roles.process_engineer", "工艺工程师") },
    { value: "rd_engineer", label: t("team.roles.rd_engineer", "研发工程师") },
    { value: "project_manager", label: t("team.roles.project_manager", "项目经理") },
    { value: "production_supervisor", label: t("team.roles.production_supervisor", "生产主管") },
  ];

  useEffect(() => {
    if (location.state?.showLessonsLearned && !lessonsShownRef.current) {
      lessonsShownRef.current = true;
      setLessonsModalOpen(true);
      setLessonsLoading(true);

      const request = requests.begin();
      const timeoutId = setTimeout(() => {
        if (!request.current()) return;
        request.cancel();
        setLessonsLoading(false);
        setLessonsModalOpen(false);
        message.warning(t("messages.searchTimeout", "检索超时，请稍后在编辑过程中使用推荐功能"));
      }, 10000);

      const problemDescription = location.state?.problemDescription;
      getCAPALessons(
        id!,
        problemDescription ? { problem_description: problemDescription } : undefined,
        { signal: request.signal }
      )
        .then((res) => {
          if (!request.current()) return;
          clearTimeout(timeoutId);
          setLessonsData(res);
          setLessonsLoading(false);
        })
        .catch((err) => {
          if (!request.current()) return;
          clearTimeout(timeoutId);
          if (!axios.isCancel(err)) {
            message.error(t("messages.searchFailed", "检索经验教训失败"));
          }
          setLessonsLoading(false);
        }).finally(request.finish);

      return () => {
        clearTimeout(timeoutId);
        request.cancel();
      };
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [location.state, id, requests]);

  const [allD7Confirmed, setAllD7Confirmed] = useState(true);
  const [d7UnconfirmedItems, setD7UnconfirmedItems] = useState<D7UnconfirmedItem[]>([]);
  const [d7SkipDialogOpen, setD7SkipDialogOpen] = useState(false);
  const [d7SkipIntent,setD7SkipIntent]=useState<object|null>(null);
  const d7SkipIntentRef=useRef<object|null>(null);
  const [d7SkipReasons, setD7SkipReasons] = useState<Record<string, string>>({});
  useEffect(()=>{if(localClosureEligible!==false){d7SkipIntentRef.current=null;setD7SkipIntent(null);setD7SkipDialogOpen(false);setD7SkipReasons({});}},[localClosureOwner,localClosureEligible]);

  const [rejectDialogOpen, setRejectDialogOpen] = useState(false);
  const [rejectReason, setRejectReason] = useState("");
  const [outcomeReview, setOutcomeReview] = useState<CapaOutcomeReview | null>(null);
  const outcomeRef = useRef<CapaOutcomeReview | null>(null);
  const [outcomeWithdrawn, setOutcomeWithdrawn] = useState(false);
  const [decisionNotice, setDecisionNotice] = useState("");
  const [decisionBusy, setDecisionBusy] = useState(false);
  const decisionLock = useRef(false);
  const onOutcomeReview = useCallback((value: CapaOutcomeReview | null) => {
    if (!credentialsCurrent()) return;
    outcomeRef.current = value;
    setOutcomeReview(value);
    setRejectReason("");
    setRejectDialogOpen(false);
    setManualLateralOpen(false);
  }, [credentialsCurrent, requests]);
  const reviewedState = capa?.status === "D8_CLOSURE" || capa?.status === "ARCHIVED";
  const coreEditable = canEdit("capa") && !reviewedState;
  const mayEditField = (field: string) => {
    const current = currentCapa.current;
    return canEdit("capa") && !!current && current.status !== "ARCHIVED"
      && (current.status !== "D8_CLOSURE" || field === "d8_closure");
  };
  const decisionReady = capa?.status === "D8_APPROVAL_PENDING" && canApprove("capa") && !decisionBusy
    && !outcomeWithdrawn && !!outcomeReview && outcomeReview.report_id === id && outcomeReview.status === capa.status
    && outcomeReview.binding_status === "pending" && !!outcomeReview.review_round_id && !outcomeReview.decision;
  const hasRestrictedOutcome = !!(outcomeReview?.local_closure || outcomeReview?.d5_measures.length);
  const canAssessSimilarRisk = decisionReady && !hasRestrictedOutcome;
  const canDownloadEvidence = reviewedState && !!outcomeReview && !hasRestrictedOutcome;

  const [aiDraftEnabled, setAiDraftEnabled] = useState(false);

  const {
    loading: draftLoading,
    draft,
    error: draftError,
    errorLevel,
    tempUnavailable,
    generate,
    clear,
    undo,
    saveUndo,
    canUndo,
  } = useAIDraft();
  const [previewOpen, setPreviewOpen] = useState(false);
  useEffect(() => {
    if (entryPhase !== "legacy" && draft && ["d4", "d5"].includes(draft.step)) {
      clear(); setPreviewOpen(false);
    }
  }, [entryPhase, draft, clear]);
  useEffect(() => {
    if (reviewedState) { clear(); setPreviewOpen(false); setLinkModal(false); setScarModalOpen(false); }
  }, [reviewedState, clear]);

  useEffect(() => {
    if (draft && !draftLoading) {
      setPreviewOpen(true);
    }
  }, [draft, draftLoading]);

  useEffect(() => {
    if (!draftError || draftLoading) return;
    if (errorLevel === "error") {
      message.error(draftError);
    } else {
      message.warning(draftError);
    }
  }, [draftError, errorLevel, draftLoading, message]);

  useEffect(() => {
    if (!id) return;
    const report = requests.begin(), sources = requests.begin(), caps = requests.begin(), suppliers = requests.begin();
    getCAPA(id, report.signal).then(value => { if (report.current()) setCapa(value); })
      .catch(() => { if (report.current()) setCapa(null); })
      .finally(() => { if (report.current()) setLoading(false); report.finish(); });
    listFMEAs({ page_size: 100 }, sources.signal).then(res => { if (sources.current()) setFmeas(res.items); })
      .catch(() => { if (sources.current()) setFmeas([]); }).finally(sources.finish);
    getAIDraftCapabilities(caps.signal).then(value => { if (caps.current()) setAiDraftEnabled(value.ai_draft_enabled); })
      .catch(() => { if (caps.current()) setAiDraftEnabled(false); }).finally(caps.finish);
    listCapaSupplierOptions({ page_size: 50 }, suppliers.signal).then(res => { if (suppliers.current()) setSuppliers(res.items); })
      .catch(() => { /* labels fall back to UUID */ }).finally(suppliers.finish);
  }, [id, requests]);

  const clearUnreadableReport = useCallback(() => {
    setCapa(null);
    setManualConflict(null);
    setLocalData({});
    setFmeas([]);
    setReviewReport(null);
    setPptLoading(false);
    onOutcomeReview(null);
    requests.invalidate();
  }, [setCapa, onOutcomeReview, requests]);

  // Reauthorize the full protected body without replacing unsaved editor values.
  useEffect(()=>{
    if(!id)return;
    const timer=setInterval(()=>{
      if(!currentCapa.current)return;
      const request=requests.begin();
      void getCAPA(id,request.signal).catch(error=>{
        if(request.current()&&[401,403,404,409].includes(error?.response?.status)){
          clearUnreadableReport();
        }
      }).finally(request.finish);
    },2000);
    return()=>clearInterval(timer);
  },[id,requests,clearUnreadableReport]);

  useEffect(() => {
    if (!id || capa?.status !== "D1_TEAM" || !canEdit("capa")) return;
    let current = true;
    void listCapaParticipants(id).then(
      (people) => { if (current) setCapaParticipants(people); },
      () => { if (current) setCapaParticipants([]); },
    );
    return () => { current = false; };
  }, [id, capa?.status, canEdit]);

  useEffect(() => {
    if (capa) {
      setLocalData({
        d1_team: capa.d1_team || [],
        d2_description: capa.d2_description || "",
        d3_interim: capa.d3_interim || "",
        d4_root_cause: capa.d4_root_cause || "",
        d5_correction: capa.d5_correction || "",
        d6_verification: capa.d6_verification || "",
        d7_prevention: capa.d7_prevention || "",
        d8_closure: capa.d8_closure || "",
      });
    }
  }, [capa]);

  const isKnowledgeStatus =
    capa?.status === "D8_CLOSURE" || capa?.status === "ARCHIVED";

  useEffect(() => {
    const lat = capa?.lateral_diffusion;
    if (
      isKnowledgeStatus &&
      lat &&
      lat.status === "done" &&
      (lat.similar_products?.length || 0) > 0 &&
      lat.decision == null
    ) {
      setLateralModalOpen(true);
    } else {
      setLateralModalOpen(false);
    }
  }, [capa?.lateral_diffusion, capa?.status, isKnowledgeStatus]);

  const handleLateralDecide = async (
    decision: "notify" | "skip",
    skipReason?: string,
  ) => {
    if (!id || !credentialsCurrent()) return;
    const request = requests.begin();
    setLateralLoading(true);
    try {
      const proj = await decideLateralDiffusion(id, {
        decision,
        skip_reason: skipReason,
      }, request.signal);
      if (!request.current()) return;
      setCapa((prev) => (prev ? { ...prev, lateral_diffusion: proj } : prev));
      setLateralModalOpen(false);
      message.success(t("lateral.decideSuccess", "横向扩散决策已保存"));
    } catch (e: unknown) {
      if (!request.current()) return;
      message.error(
        formatCapaAdvanceError(
          e,
          t("lateral.decideFailed", "横向扩散决策失败"),
          {
            blocked: t("lateral.blocked", "横向扩散被阻断：LLM 未配置"),
            failed: t("lateral.failed", "横向扩散失败，可重试"),
          },
        ),
      );
    } finally {
      if (request.current()) setLateralLoading(false);
      request.finish();
    }
  };

  const handleLateralRerun = async () => {
    if (!id || !credentialsCurrent()) return;
    const request = requests.begin();
    setLateralRerunLoading(true);
    try {
      const proj = await rerunLateralDiffusion(id, request.signal);
      if (!request.current()) return;
      setCapa((prev) => (prev ? { ...prev, lateral_diffusion: proj } : prev));
      message.success(t("lateral.rerun", "重新检查"));
    } catch (e: unknown) {
      if (!request.current()) return;
      message.error(
        formatCapaAdvanceError(
          e,
          t("lateral.failed", "横向扩散失败，可重试"),
          {
            blocked: t("lateral.blocked", "横向扩散被阻断：LLM 未配置"),
            failed: t("lateral.failed", "横向扩散失败，可重试"),
          },
        ),
      );
    } finally {
      if (request.current()) setLateralRerunLoading(false);
      request.finish();
    }
  };

  const loadKnowledgeEntry = async (report: CAPAReport) => {
    if (!report.report_id || !credentialsCurrent()) return;
    const request = requests.begin();
    setKnowledgeLoading(true);
    setKnowledgeLoadError(null);
    try {
      const entry = await findCapaKnowledgeEntry(report.report_id, {
        document_no: report.document_no,
        product_line_code: report.product_line_code,
      }, request.signal);
      if (!request.current()) return;
      setKnowledgeEntry(entry);
    } catch (e: unknown) {
      if (!request.current()) return;
      // Distinguish load failure (network/403/500) from genuine absence.
      // Absence is `null` from findCapaKnowledgeEntry (200 + no match).
      setKnowledgeEntry(null);
      const status = (e as { response?: { status?: number } })?.response?.status;
      if (status === 403) {
        setKnowledgeLoadError(
          t("knowledge.loadForbidden", "无权限查看知识库条目"),
        );
      } else if (status && status >= 500) {
        setKnowledgeLoadError(
          t("knowledge.loadServerError", "知识库加载失败，请稍后重试"),
        );
      } else {
        setKnowledgeLoadError(
          t("knowledge.loadFailed", "知识库加载失败，请稍后重试"),
        );
      }
    } finally {
      if (request.current()) setKnowledgeLoading(false);
      request.finish();
    }
  };

  useEffect(() => {
    if (!capa || !isKnowledgeStatus) {
      setKnowledgeEntry(null);
      setKnowledgeError(null);
      setKnowledgeLoadError(null);
      return;
    }
    void loadKnowledgeEntry(capa);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [capa?.report_id, capa?.status]);

  const sinkErrorLabels = {
    blocked: t("knowledge.sinkBlocked", "知识库沉淀被阻断：LLM 未配置，请在 AI 配置中设置凭证"),
    failed: t("knowledge.sinkFailed", "知识库沉淀失败，可重试关闭或重新沉淀"),
  };

  const handleResinkKnowledge = async () => {
    if (!id || !credentialsCurrent()) return;
    const request = requests.begin();
    setKnowledgeResinking(true);
    setKnowledgeError(null);
    try {
      const result = await sinkKnowledge(id, request.signal);
      if (!request.current()) return;
      message.success(t("knowledge.resinkSuccess", "知识库已重新沉淀"));
      setKnowledgeEntry((prev) =>
        prev
          ? {
              ...prev,
              entry_id: result.entry_id,
              document_no: result.document_no,
              title: result.title,
              embedding_status: result.embedding_status,
            }
          : {
              entry_id: result.entry_id,
              source_type: result.source_type,
              source_id: result.source_id,
              document_no: result.document_no,
              title: result.title,
              severity: capa?.severity ?? null,
              product_line_code: capa?.product_line_code ?? "",
              factory_id: "",
              status: "active",
              embedding_status: result.embedding_status,
              embedding_id: null,
              lesson_summary: null,
              tags: [],
              created_at: new Date().toISOString(),
            },
      );
      if (capa) await loadKnowledgeEntry(capa);
      if (!request.current()) return;
    } catch (e: unknown) {
      if (!request.current()) return;
      const msg = formatCapaAdvanceError(
        e,
        t("knowledge.resinkFailed", "重新沉淀失败"),
        sinkErrorLabels,
      );
      setKnowledgeError(msg);
      message.error(msg);
    } finally {
      if (request.current()) setKnowledgeResinking(false);
      request.finish();
    }
  };

  const embeddingStatusColor = (status: string | undefined): string => {
    if (status === "ready") return "success";
    if (status === "failed") return "error";
    return "processing";
  };

  const embeddingStatusLabel = (status: string | undefined): string => {
    if (status === "ready") return t("knowledge.embeddingReady", "向量就绪");
    if (status === "failed") return t("knowledge.embeddingFailed", "向量失败");
    return t("knowledge.embeddingPending", "向量处理中");
  };

  const currentStep = capa ? (stepIndex[capa.status] ?? 0) : 0;

  const handleUpdate = async (field: string, value: unknown, throwOnError = false, origin: "manual" | "legacy_ai" = "manual") => {
    if (origin === "legacy_ai" && ["d4_root_cause", "d5_correction"].includes(field) && entryPhase !== "legacy") {
      clear(); setPreviewOpen(false);
      if (throwOnError) throw new Error("CAPA_ENTRY_RETIRED_REFRESH_REPORT");
      return;
    }
    if (!id || !credentialsCurrent() || !mayEditField(field)) {
      if (throwOnError) throw new Error("CAPA_REVIEWED_CONTENT_LOCKED");
      return;
    }
    if (capa) {
      const storedValue = capa[field as keyof CAPAReport];
      if (JSON.stringify(storedValue) === JSON.stringify(value) ||
        ((field === "d4_root_cause" || field === "d5_correction") && storedValue == null && value === "")) return;
    }
    const request = requests.begin();
    setSaving(true);
    try {
      const version = ["d4_root_cause", "d5_correction"].includes(field) && capa?.entry_epoch !== undefined
        ? { expected_material_version: capa.material_version, expected_entry_epoch: capa.entry_epoch } : {};
      const updated = await updateCAPA(id, { [field]: value, ...version }, request.signal);
      if (!request.current()) {
        if (throwOnError) throw new axios.CanceledError("CAPA view invalidated");
        return;
      }
      setCapa(updated);
    } catch (e) {
      if (!request.current()) {
        if (throwOnError) throw new axios.CanceledError("CAPA view invalidated");
        return;
      }
      if ((e as any)?.response?.status === 409 && ["d4_root_cause", "d5_correction"].includes(field)) {
        if (origin === "legacy_ai") { clear(); setPreviewOpen(false); }
        try {
          const current = await getCAPA(id, request.signal);
          if (request.current()) {
            observeEntryPhase(current.entry_phase);
            if (origin === "manual") setManualConflict({ field, input: value, current });
          }
        } catch {
          if (request.current()) { setManualConflict(null); setCapa(null); setLocalData({}); }
        }
      } else message.error(tc("messages.saveFailed", "保存失败"));
      if (throwOnError) throw e;
    } finally {
      if (request.current()) setSaving(false);
      request.finish();
    }
  };

  const refreshCapa = async () => {
    if (!credentialsCurrent()) throw new axios.CanceledError("CAPA view invalidated");
    const request = requests.begin();
    try {
      const updated = await getCAPA(id!, request.signal);
      if (request.current()) setCapa(updated);
    } catch (error) {
      const status = (error as { response?: { status?: number } })?.response?.status;
      if (request.current() && status && [401, 403, 404, 409].includes(status)) clearUnreadableReport();
      throw error;
    } finally { request.finish(); }
  };

  const refreshWrittenFields = (step?: "d4" | "d5") => {
    if (!credentialsCurrent()) return;
    if (step !== "d4") setD5MeasuresRevision(value => value + 1);
    void refreshCapa().catch(() => {});
    const fieldId = step === "d4" ? "r6-d4-root-cause" : step === "d5" ? "r6-d5-formal-measures" : null;
    if (fieldId) document.getElementById(fieldId)?.scrollIntoView?.({ block: "start" });
  };

  const stepToField: Record<string, string> = {
    d2: "d2_description", d3: "d3_interim", d4: "d4_root_cause",
    d5: "d5_correction", d6: "d6_verification", d7: "d7_prevention", d8: "d8_closure",
  };

  const confirmManualConflict = async () => {
    if (!manualConflict || !id || conflictBusy || !credentialsCurrent() || !mayEditField(manualConflict.field)) return;
    const request = requests.begin(); const seen = manualConflict; setConflictBusy(true);
    try {
      const updated = await updateCAPA(id, { [seen.field]: seen.input,
        expected_material_version: seen.current.material_version, expected_entry_epoch: seen.current.entry_epoch }, request.signal);
      if (request.current()) { setCapa(updated); observeEntryPhase(updated.entry_phase); setManualConflict(null); }
    } catch (error) {
      if (!request.current()) return;
      if ((error as any)?.response?.status === 409) {
        try { const current = await getCAPA(id, request.signal); if (request.current()) setManualConflict({ ...seen, current }); }
        catch { if (request.current()) { setManualConflict(null); setCapa(null); setLocalData({}); } }
      } else message.error(tc("messages.saveFailed", "保存失败"));
    } finally { if (request.current()) setConflictBusy(false); request.finish(); }
  };

  const handleGenerate = (step: string, format: DraftFormat) => {
    if (!id || !credentialsCurrent() || !mayEditField(stepToField[step]) || (["d4", "d5"].includes(step) && entryPhase !== "legacy")) return;
    clear();
    generate(id, step, format);
  };

  const handleReplace = async () => {
    if (!draft || (["d4", "d5"].includes(draft.step) && entryPhase !== "legacy")) return;
    const field = stepToField[draft.step];
    if (!field || !credentialsCurrent() || !mayEditField(field)) return;
    const request = requests.begin();
    const originalValue = localData[field] || "";
    saveUndo(field, originalValue);
    setLocalData((p) => ({ ...p, [field]: draft.content }));
    try {
      await handleUpdate(field, draft.content, true, "legacy_ai");
    } catch {
      if (!request.current()) return;
      setLocalData((p) => ({ ...p, [field]: originalValue }));
      return;
    } finally { request.finish(); }
    if (!request.current()) return;
    setPreviewOpen(false);
    clear();
  };

  const handleAppend = async () => {
    if (!draft || (["d4", "d5"].includes(draft.step) && entryPhase !== "legacy")) return;
    const field = stepToField[draft.step];
    if (!field || !credentialsCurrent() || !mayEditField(field)) return;
    const request = requests.begin();
    const originalValue = localData[field] || "";
    const appended = originalValue ? `${originalValue}\n\n${draft.content}` : draft.content;
    saveUndo(field, originalValue);
    setLocalData((p) => ({ ...p, [field]: appended }));
    try {
      await handleUpdate(field, appended, true, "legacy_ai");
    } catch {
      if (!request.current()) return;
      setLocalData((p) => ({ ...p, [field]: originalValue }));
      return;
    } finally { request.finish(); }
    if (!request.current()) return;
    setPreviewOpen(false);
    clear();
  };

  const handleUndo = (field: string) => {
    if (!credentialsCurrent() || !mayEditField(field)) return;
    if (["d4_root_cause", "d5_correction"].includes(field) && entryPhase !== "legacy") return;
    const prev = undo(field);
    if (prev !== undefined) {
      setLocalData((p) => ({ ...p, [field]: prev }));
      handleUpdate(field, prev, false, "legacy_ai");
      message.success(t("messages.undoSuccess", "已撤销 AI 修改"));
    }
  };

  const renderLabelWithDraft = (step: string, label: string) => {
    const field = stepToField[step];
    const legacyStepAllowed = !["d4", "d5"].includes(step) || entryPhase === "legacy";
    const hasHistory = legacyStepAllowed && canUndo(field);
    const showAIButton = legacyStepAllowed && aiDraftEnabled && coreEditable && mayEditField(field);
    return (
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
        <span style={{ color: "var(--qf-text-secondary)", fontWeight: 500 }}>{label}</span>
        <Space size="small">
          {hasHistory && coreEditable && mayEditField(field) && (
            <Button
              size="small"
              type="link"
              icon={<UndoOutlined />}
              onClick={() => handleUndo(field)}
            >
              {t("actions.undoChange", "撤销修改")}
            </Button>
          )}
          {showAIButton && (
            <span data-e2e="capa-ai-draft">
              <AIDraftButton
                loading={draftLoading}
                tempUnavailable={tempUnavailable}
                error={errorLevel === "error" ? draftError : null}
                onGenerate={(format) => handleGenerate(step, format)}
              />
            </span>
          )}
        </Space>
      </div>
    );
  };

  const reportAdvanceError = (e: unknown) => {
    message.error(
      formatCapaAdvanceError(e, t("messages.advanceFailed", "推进失败"), sinkErrorLabels),
    );
  };

  const handleAdvance = async () => {
    if (!id || !credentialsCurrent() || !coreEditable || capa?.status === "D8_APPROVAL_PENDING") return;
    if(capa?.status==="D7_PREVENTION"&&(localClosureOwnerRef.current!==localClosureOwner||localClosureEligible===null))return;
    // D7_PREVENTION 未全确认 → skip 对话框
    if (capa?.status === "D7_PREVENTION" && localClosureEligible===false && !allD7Confirmed) {
      const intent={};d7SkipIntentRef.current=intent;setD7SkipIntent(intent);
      setD7SkipDialogOpen(true);
      return;
    }
    // 分支态显式 target_state；线性态（D1-D6、D8_CLOSURE→ARCHIVED 已单独处理）传空对象（无 target_state）
    const branchTarget: Record<string, string> = {
      D7_PREVENTION: "D7_COMPLETED",
      D7_COMPLETED: "D8_GATE_PENDING",
      D8_GATE_PENDING: "D8_APPROVAL_PENDING",
    };
    const target = branchTarget[capa?.status || ""];
    const request = requests.begin();
    try {
      const updated = await advanceCAPA(id, target ? { target_state: target } : {}, request.signal);
      if (!request.current()) return;
      setCapa(updated);
      message.success(t("messages.advanceSuccess", "已推进到下一步"));
    } catch (e: unknown) {
      if (!request.current()) return;
      reportAdvanceError(e);
    } finally { request.finish(); }
  };

  const handleD7SkipConfirm = async (intent:object|null) => {
    if (!id || !credentialsCurrent() || !coreEditable || capa?.status !== "D7_PREVENTION"
      || localClosureOwnerRef.current!==localClosureOwner || localClosureEligibilityRef.current!==false
      || !intent || d7SkipIntentRef.current!==intent) return;
    d7SkipIntentRef.current=null;
    const request = requests.begin();
    setD7SkipDialogOpen(false);

    const globalReason = (d7SkipReasons["__global__"] || "").trim();
    const skipReasonsList = d7UnconfirmedItems.map((item) => ({
      fmea_id: item.fmea_id,
      node_id: item.failure_mode_node_id,
      reason: globalReason || t("d7.skipReasonEmpty", "未填写理由"),
    }));

    try {
      const updated = await advanceCAPA(id, {
        target_state: "D7_COMPLETED",
        d7_skip_reasons: skipReasonsList.length > 0 ? skipReasonsList : undefined,
      }, request.signal);
      if (!request.current()) return;
      setCapa(updated);
      message.success(t("messages.advanceSuccess", "已推进到下一步"));
      setD7SkipReasons({});
      setD7UnconfirmedItems([]);
    } catch (e: unknown) {
      if (!request.current()) return;
      reportAdvanceError(e);
    } finally { request.finish(); }
  };

  const queryDecisionState = async () => {
    const request = requests.begin();
    try {
      const actual = await getCAPA(id!, request.signal);
      if (!request.current()) return;
      setCapa(actual);
      // Even if the server is still pending, only an explicit material reload can supply new expectations.
    } catch {
      if (request.current()) { setCapa(null); onOutcomeReview(null); }
    } finally { request.finish(); }
  };

  const decideOutcome = async (target_state: "D8_CLOSURE" | "D7_PREVENTION") => {
    const review = outcomeRef.current;
    if (!id || !credentialsCurrent() || decisionLock.current || !decisionReady || !review
      || review !== outcomeReview || !review.review_round_id || (target_state === "D7_PREVENTION" && !rejectReason.trim())) return;
    const reason = rejectReason.trim();
    const conclusion = closureConclusion.trim();
    decisionLock.current = true; setDecisionBusy(true);
    // Consume the seen token once. Never silently reread and auto-submit after uncertainty/conflict.
    onOutcomeReview(null); setOutcomeWithdrawn(true); setDecisionNotice("");
    const request = requests.begin();
    try {
      const updated = await advanceCAPA(id, {
        target_state,
        expected_outcome_revision: review.revision,
        expected_review_round_id: review.review_round_id,
        ...(target_state === "D7_PREVENTION" ? { reject_reason: reason } : {}),
        ...(target_state === "D8_CLOSURE" && conclusion ? { closure_conclusion: conclusion } : {}),
      }, request.signal);
      if (!request.current()) return;
      setCapa(updated); setOutcomeWithdrawn(false);
      message.success(t(target_state === "D8_CLOSURE" ? "messages.approveSuccess" : "messages.rejectSuccess"));
    } catch (e) {
      if (!request.current()) return;
      const status = (e as { response?: { status?: number } })?.response?.status;
      if ([401, 403, 404].includes(status ?? 0)) {
        requests.invalidate(); setCapa(null); onOutcomeReview(null);
        message.error(t("outcome.denied"));
      } else {
        setDecisionNotice(t(status === 409 ? "outcome.conflict" : "outcome.uncertain"));
        reportAdvanceError(e);
        // A timeout may mean the decision committed. Query state, never replay the POST.
        await queryDecisionState();
        if (!request.current()) return;
      }
    } finally {
      if (request.current()) { decisionLock.current = false; setDecisionBusy(false); }
      request.finish();
    }
  };
  const handleApprove = () => decideOutcome("D8_CLOSURE");

  const handleArchive = async () => {
    if (!id || !credentialsCurrent() || capa?.status !== "D8_CLOSURE" || !canApprove("capa")) return;
    const request = requests.begin();
    try {
      const updated = await advanceCAPA(id, {}, request.signal);  // target_state 缺省 → ARCHIVED（线性）
      if (!request.current()) return;
      setCapa(updated);
      message.success(t("messages.archiveSuccess", "已归档"));
    } catch (e: unknown) {
      if (!request.current()) return;
      reportAdvanceError(e);
    } finally { request.finish(); }
  };

  const handleRejectSubmit = () => decideOutcome("D7_PREVENTION");

  const handleDownloadEvidence = async () => {
    if (!capa || !canDownloadEvidence || !credentialsCurrent()) return;
    const request = requests.begin();
    setEvidenceLoading(true);
    try {
      await downloadCapaEvidence(capa.report_id, capa.document_no, request.signal);
    } catch (error) {
      if (!request.current()) return;
      const data = axios.isAxiosError(error) ? error.response?.data : undefined;
      let detail: string | undefined;
      if (data instanceof Blob) {
        const body = await data.text().then(JSON.parse).catch(() => null);
        if (typeof body?.detail === "string") detail = body.detail;
      }
      if (request.current()) message.error(detail || t("evidence.downloadFailed", "无法下载正式证据包"));
    } finally {
      if (request.current()) setEvidenceLoading(false);
      request.finish();
    }
  };

  const handleGeneratePpt = async (mode: "model" | "local" = "model") => {
    if (!capa || !credentialsCurrent()) return;
    const request = requests.begin();
    setPptLoading(true);setReviewReport(null);
    try {
      const { reviewStatus, reviewRounds, exportId } = await generatePpt(capa.report_id, request.signal,mode);
      if (!request.current()) return;
      if (reviewStatus === "skipped") {
        message.warning(mode==="local"?t("r6.localPptDone"):t("capa:ppt.llmNotConfigured"));
      } else if (reviewStatus === "needs_review") {
        // rounds=0 = 内置规则校验未通过（数据/结构缺口）；>0 = LLM 审查 3 轮仍不合格
        message.warning(reviewRounds > 0
          ? t("capa:ppt.needsReview", { rounds: reviewRounds })
          : t("capa:ppt.needsReviewRuleIssues"));
        if (exportId) {
          const { reviewReport: rr } = await getPptExportReviewReport(capa.report_id, exportId, request.signal);
          if (!request.current()) return;
          setReviewReport(rr);
        }
      } else {
        message.success(t("capa:ppt.generated", { rounds: reviewRounds }));
      }
    } catch(error) {
      if (!request.current()) return;
      const status=(error as {response?:{status?:number}})?.response?.status;
      if(status&&[401,403,404,409].includes(status)){setCapa(null);setManualConflict(null);setLocalData({});setFmeas([]);setReviewReport(null);setPptLoading(false);onOutcomeReview(null);requests.invalidate();}
      message.error(t("capa:ppt.generateFailed"));
    } finally {
      if (request.current()) setPptLoading(false);
      request.finish();
    }
  };

  const handleLinkFMEA = async (fmeaId: string) => {
    if (!id || !credentialsCurrent() || !coreEditable || !mayEditField("fmea_ref_id")) return;
    const request = requests.begin();
    try {
      const updated = await linkFMEA(id, fmeaId, request.signal);
      if (!request.current()) return;
      setCapa(updated);
      setLinkModal(false);
      message.success(t("messages.linkFMEASuccess", "已关联 FMEA"));
    } catch { if (request.current()) message.error(t("messages.linkFMEAFailed", "关联失败")); }
    finally { request.finish(); }
  };

  const buildScarDescriptionPrefill = (report: CAPAReport) => {
    // Narrative only — lots live in affected_batches so [] = clear is honored server-side
    const parts = [`${report.document_no} ${report.title}`.trim()];
    if (report.d2_description) parts.push(`[问题描述] ${report.d2_description}`);
    if (report.d4_root_cause) parts.push(`[根因] ${report.d4_root_cause}`);
    return parts.join("\n");
  };

  const openScarModal = async () => {
    if (!capa || !credentialsCurrent() || !coreEditable) return;
    const request = requests.begin();
    scarForm.setFieldsValue({
      supplier_id: capa.supplier_id || undefined,
      description: buildScarDescriptionPrefill(capa),
      requested_action: undefined,
      due_date: undefined,
      affected_batches: capa.d3_affected_lots || [],
    });
    setScarModalOpen(true);
    try {
      const res = await listCapaSupplierOptions({ page_size: 50 }, request.signal);
      if (!request.current()) return;
      setSuppliers(res.items);
    } catch {
      // keep empty list; user can still search
    } finally { request.finish(); }
  };

  const supplierEditable =
    canEdit("capa") &&
    !["D7_COMPLETED", "D8_GATE_PENDING", "D8_APPROVAL_PENDING", "D8_CLOSURE", "ARCHIVED"].includes(
      capa?.status ?? "",
    ) &&
    !supplierLocked &&
    !capa?.supplier_risk_input;

  const handleSupplierChange = async (supplierId: string | null) => {
    if (!id || !credentialsCurrent() || !supplierEditable || !coreEditable) return;
    const request = requests.begin();
    try {
      const updated = await updateCAPA(id, { supplier_id: supplierId }, request.signal);
      if (!request.current()) return;
      setCapa(updated);
      // If backend froze (input already exists), reflect lock for subsequent edits
      if (updated.supplier_risk_input) setSupplierLocked(true);
      message.success(t("messages.supplierSaved", "供应商已保存"));
    } catch (err: any) {
      if (!request.current()) return;
      const detail = err?.response?.data?.detail;
      if (typeof detail === "string" && detail.includes("供应商风险输入")) {
        setSupplierLocked(true);
      }
      message.error(detail || t("messages.supplierSaveFailed", "供应商保存失败"));
    } finally { request.finish(); }
  };

  const handleTriggerScar = async () => {
    if (!id || !credentialsCurrent() || !coreEditable) return;
    const request = requests.begin();
    try {
      const values = await scarForm.validateFields();
      if (!request.current()) return;
      setScarSubmitting(true);
      await triggerScar(id, {
        supplier_id: values.supplier_id,
        description: values.description || undefined,
        requested_action: values.requested_action || undefined,
        due_date: values.due_date
          ? (values.due_date as { format: (f: string) => string }).format("YYYY-MM-DD")
          : undefined,
        affected_batches: values.affected_batches || [],
      }, request.signal);
      if (!request.current()) return;
      const updated = await getCAPA(id, request.signal);
      if (!request.current()) return;
      setCapa(updated);
      setScarModalOpen(false);
      scarForm.resetFields();
      message.success(t("messages.triggerScarSuccess", "SCAR 发起成功"));
    } catch (err: any) {
      if (!request.current()) return;
      if (err?.errorFields) return; // form validation
      message.error(t("messages.triggerScarFailed", "SCAR 发起失败"));
    } finally {
      if (request.current()) setScarSubmitting(false);
      request.finish();
    }
  };

  if (loading) return <Spin size="large" style={{ display: "block", margin: "100px auto" }} />;
  const d5Label = t("fields.d5Label", "永久纠正措施");
  if (!capa) return <>
    <Empty description={t("messages.capaNotFound", "8D 报告未找到")} />
    <p>报告正文不可用，可按当前来源权限核对正式措施。</p>
    <Button onClick={() => void refreshCapa().catch(() => {})}>重新读取报告</Button>
    {id && <D5CorrectionField capaId={id} label={d5Label} fieldName={d5Label} />}
  </>;

  const d5Field = <D5CorrectionField
    capaId={capa.report_id}
    label={capa.status === "D5_CORRECTION" ? renderLabelWithDraft("d5", d5Label) : d5Label}
    fieldName={d5Label}
    revision={d5MeasuresRevision}
    editor={capa.status === "D5_CORRECTION" ? {
      value: localData.d5_correction ?? capa.d5_correction ?? "",
      disabled: !coreEditable,
      onChange: value => setLocalData(data => ({ ...data, d5_correction: value })),
      onCommit: value => void handleUpdate("d5_correction", value),
    } : undefined}
    onChanged={() => void refreshCapa().catch(() => {})}
  />;

  const actions = (
    <Space>
      {!["D4_ROOT_CAUSE", "D5_CORRECTION"].includes(capa.status) &&
        <R6SuggestionHistory capaId={capa.report_id} reportLabel={capa.document_no} onChanged={() => refreshWrittenFields()} />}
      {agentTasks?.available && agentTasks.canStart && (
        <Button onClick={() => agentTasks.beginCreate(capa.report_id)}>以本报告创建任务</Button>
      )}
      {capa.fmea_ref_id && (
        <Tag style={{ background: "var(--qf-green-dim)", color: "var(--qf-green)", borderColor: "var(--qf-green)" }} icon={<LinkOutlined />}>
          {t("fmea.linked", "已关联 FMEA")}
        </Tag>
      )}
      <RelatedFMEALink fmeaRefId={capa.fmea_ref_id ?? null} fmeaNodeId={capa.fmea_node_id ?? null} />
      {coreEditable && (
        <Button icon={<LinkOutlined />} onClick={() => setLinkModal(true)}>
          {capa.fmea_ref_id ? t("fmea.changeFMEA", "更换FMEA关联") : t("fmea.linkFMEA", "关联FMEA")}
        </Button>
      )}
      {capa.status !== "ARCHIVED" && canEdit('capa') && (
        <>
          {capa.status === "D8_APPROVAL_PENDING" && canApprove('capa') && (decisionReady || decisionBusy) && (
            <>
              <Button type="primary" disabled={!decisionReady} loading={decisionBusy} icon={<CheckOutlined />} onClick={handleApprove} data-e2e="capa-approve" data-testid="capa-outcome-approve">
                {t("reject.approve", "审批关闭")}
              </Button>
              <Button danger disabled={!decisionReady} icon={<UndoOutlined />} onClick={() => { if (decisionReady) setRejectDialogOpen(true); }} data-e2e="capa-reject">
                {t("reject.confirm", "驳回")}
              </Button>
              {canAssessSimilarRisk && <Button onClick={() => setManualLateralOpen(true)} disabled={!_user?.user_id}>
                {t("lateral.manualAction", "人工评估相似风险")}
              </Button>}
            </>
          )}
          {capa.status === "D8_CLOSURE" && canApprove('capa') && (
            <Button type="primary" icon={<ArrowRightOutlined />} onClick={handleArchive} data-e2e="capa-archive">
              {t("reject.archive", "归档")}
            </Button>
          )}
          {!["D8_GATE_PENDING", "D8_APPROVAL_PENDING", "D8_CLOSURE"].includes(capa.status) && (
            <Button type="primary" icon={<ArrowRightOutlined />} disabled={capa.status==="D7_PREVENTION"&&localClosureEligible===null} onClick={handleAdvance} data-e2e="capa-advance">
              {t("actions.advance", "推进下一步")}
            </Button>
          )}
        </>
      )}
      {canCreate("capa") && (capa.status === "D8_CLOSURE" || capa.status === "ARCHIVED") && (
        <><Button icon={<FilePptOutlined />} loading={pptLoading} onClick={()=>void handleGeneratePpt()} data-e2e="capa-ppt">
          {t("capa:ppt.generate")}
        </Button>
        <Button icon={<FilePptOutlined/>} loading={pptLoading} onClick={()=>void handleGeneratePpt('local')}>{t("r6.localPpt")}</Button></>
      )}
      {canDownloadEvidence && (
        <Button icon={<FileExcelOutlined />} loading={evidenceLoading} onClick={handleDownloadEvidence}>
          {t("evidence.download", "下载 Excel 证据包")}
        </Button>
      )}
    </Space>
  );

  const subtitle = (
    <Space size="middle">
      <span style={{ fontFamily: "var(--qf-font-mono)", color: "var(--qf-text-secondary)" }}>{capa.document_no}</span>
      <StatusBadge status={severityMap[capa.severity] || "warning"}>{capa.severity}</StatusBadge>
    </Space>
  );

  return (
    <PageShell
      title={<Space><Button icon={<ArrowLeftOutlined />} onClick={() => navigate("/capa")}>{tc("actions.back", "返回")}</Button><Title level={4} style={{ margin: 0, color: "var(--qf-text-primary)" }}>{capa.title}</Title></Space>}
      subtitle={subtitle}
      actions={actions}
    >
      <Steps current={currentStep} items={stepItems} style={{ marginBottom: 24 }} />

      <Row gutter={16}>
        <Col xs={24} lg={16}>
          {["D8_APPROVAL_PENDING", "D8_CLOSURE", "ARCHIVED"].includes(capa.status) && (
            outcomeWithdrawn ? <DataCard title={t("outcome.title")}>
              <Alert type="warning" showIcon message={decisionNotice || t("outcome.unavailable")} />
              <Button disabled={decisionBusy} onClick={async () => {
                const request = requests.begin();
                await queryDecisionState();
                if (!request.current()) return;
                setOutcomeWithdrawn(false); setDecisionNotice(""); request.finish();
              }}>{t("outcome.reload")}</Button>
            </DataCard> : <CapaOutcomeReviewPanel reportId={id!} status={capa.status} canApprove={canApprove("capa")}
              credentialIdentity={credentialIdentity} onReviewChange={onOutcomeReview} />
          )}
          {capa.status === "D8_APPROVAL_PENDING" && canApprove("capa") && (
            <Form layout="vertical">
              <Form.Item htmlFor="capa-closure-conclusion" label={t("approval.closureConclusion", "正式关闭结论")}>
                <TextArea id="capa-closure-conclusion" rows={2} value={closureConclusion} maxLength={8000} placeholder={capa.d8_closure ?? undefined}
                  onChange={(event) => setClosureConclusion(event.target.value)} />
              </Form.Item>
            </Form>
          )}
          {capa.status !== "D5_CORRECTION" && d5Field}
          {["D7_PREVENTION","D7_COMPLETED","D8_GATE_PENDING"].includes(capa.status)&&<CapaLocalClosure capaId={id!} status={capa.status} onChanged={()=>refreshCapa()} onEligibility={onLocalClosureEligibility}/>}
          {capa.status !== "D8_APPROVAL_PENDING" && <DataCard title={t("detail.currentStepDetails", "当前步骤详情")}>
            {capa.status === "D1_TEAM" && (
              <div>
                <Table
                  className="qf-table"
                  dataSource={localData.d1_team || []}
                  rowKey="name"
                  size="small"
                  pagination={false}
                  columns={[
                    { title: t("team.name", "成员姓名"), dataIndex: "name", key: "name" },
                    { title: t("team.role", "项目职责"), dataIndex: "role", key: "role" },
                    {
                      title: tc("table.operations", "操作"),
                      key: "action",
                      width: 80,
                      render: (_, record: any) => (
                        <Button
                          type="text"
                          danger
                          disabled={!canEdit('capa')}
                          icon={<DeleteOutlined />}
                          onClick={() => {
                            const filtered = (localData.d1_team || []).filter(
                              (m: any) => m.name !== record.name
                            );
                            handleUpdate("d1_team", filtered);
                          }}
                        />
                      ),
                    },
                  ]}
                />
                {canEdit('capa') && (
                  <Space wrap style={{ marginTop: 16 }}>
                    <Input
                      placeholder={t("team.namePlaceholder", "成员姓名")}
                      value={newMemberName}
                      onChange={(e) => { setNewMemberName(e.target.value); setNewMemberUser(undefined); }}
                      style={{ width: 150 }}
                    />
                    <Select
                      aria-label={t("team.activeParticipant", "选择获授权成员")}
                      placeholder={t("team.activeParticipant", "选择获授权成员")}
                      showSearch optionFilterProp="label" allowClear value={newMemberUser} style={{ width: 175 }}
                      options={capaParticipants.map((person) => ({ value: person.user_id,
                        label: person.display_name || person.username }))}
                      onChange={(userId) => {
                        const person = capaParticipants.find((item) => item.user_id === userId);
                        setNewMemberUser(userId);
                        if (person) setNewMemberName(person.display_name || person.username);
                      }}
                    />
                    <Select
                      value={newMemberRole}
                      onChange={(val) => setNewMemberRole(val)}
                      style={{ width: 150 }}
                      options={roleOptions}
                    />
                    <Button
                      type="primary"
                      icon={<PlusOutlined />}
                      onClick={() => {
                        if (newMemberRole === "owner" && !newMemberUser) {
                          message.warning(t("team.ownerRequiresAccount", "请选择有当前厂线权限的负责人"));
                          return;
                        }
                        if (!newMemberName.trim()) {
                          message.warning(t("messages.enterName", "请输入姓名"));
                          return;
                        }
                        const exists = (localData.d1_team || []).some(
                          (m: any) => m.name === newMemberName.trim()
                        );
                        if (exists) {
                          message.warning(t("messages.memberExists", "成员已存在"));
                          return;
                        }
                        const newTeam = [
                          ...(localData.d1_team || []),
                          { name: newMemberName.trim(), role: newMemberRole, user_id: newMemberUser },
                        ];
                        handleUpdate("d1_team", newTeam);
                        setNewMemberName("");
                        setNewMemberUser(undefined);
                      }}
                    >
                      {t("actions.addMember", "添加成员")}
                    </Button>
                    <Input type="date" aria-label={t("detail.dueDate", "期限")} style={{ width: 150 }}
                      defaultValue={capa.due_date || ""} key={`${capa.report_id}-${capa.due_date || ""}`}
                      onBlur={(event) => void handleUpdate("due_date", event.target.value || null)} />
                  </Space>
                )}
              </div>
            )}

            {capa.status === "D2_DESCRIPTION" && (
              <>
                <Form layout="vertical">
                  <Form.Item label={renderLabelWithDraft("d2", t("fields.d2Label", "5W2H 问题描述"))}>
                    <TextArea
                      rows={6}
                      disabled={!canEdit('capa')}
                      value={localData.d2_description || ""}
                      onChange={(e) => setLocalData({ ...localData, d2_description: e.target.value })}
                      onBlur={() => handleUpdate("d2_description", localData.d2_description)}
                      placeholder="What / Who / When / Where / Why / How / How much"
                    />
                  </Form.Item>
                </Form>
              <CapaProblemFactPanel key={capa.report_id} report={capa} canEdit={canEdit("capa")} saving={_saving}
                onSave={async (updates) => {
                  setSaving(true);
                  try {
                    const updated = await updateCAPA(capa.report_id, updates);
                    setCapa(updated);
                    message.success(t("fact.saved", "已保存批次与量测凭证"));
                  } catch (error) {
                    const detail = axios.isAxiosError(error) ? error.response?.data?.detail : undefined;
                    message.error(typeof detail === "string" ? detail : tc("messages.saveFailed", "保存失败"));
                  } finally {
                    setSaving(false);
                  }
                }} />
              </>
            )}

            {capa.status === "D3_INTERIM" && (
              <>
                <D3ContainmentPanel capa={capa} canEdit={coreEditable} />
                <Form layout="vertical">
                  <Form.Item label={renderLabelWithDraft("d3", t("fields.d3Label", "临时遏制措施"))}>
                    <TextArea
                      rows={4}
                      disabled={!canEdit('capa')}
                      value={localData.d3_interim || ""}
                      onChange={(e) => setLocalData({ ...localData, d3_interim: e.target.value })}
                      onBlur={() => handleUpdate("d3_interim", localData.d3_interim)}
                    />
                  </Form.Item>
                </Form>
              </>
            )}

            {capa.status === "D4_ROOT_CAUSE" && (
              <>
                <R6ReportAssistant reportId={capa.report_id} reportLabel={capa.document_no} step="d4"
                    productLine={capa.product_line_code} linkedFmea={capa.fmea_ref_id} linkedNode={capa.fmea_node_id} canStart={!!(coreEditable && agentTasks?.available && agentTasks.canStart && entryPhase !== "draining" && !localData.d4_root_cause?.trim())}
                    onWritten={() => refreshWrittenFields("d4")} />
                {entryPhase === "legacy" && <D4RecPanel
                  capaId={id!}
                  canAdopt={coreEditable}
                  beforeAdopt={async () => {
                    await handleUpdate("d4_root_cause", localData.d4_root_cause, true);
                  }}
                  onAdopted={() => refreshCapa()}
                />}
                <Form layout="vertical">
                  <Form.Item htmlFor="r6-d4-root-cause" label={renderLabelWithDraft("d4", t("fields.d4Label", "根因分析 (5Why / 鱼骨图)"))}>
                    <TextArea
                      id="r6-d4-root-cause"
                      rows={6}
                      disabled={!coreEditable}
                      aria-label={t("fields.d4Label", "根因分析 (5Why / 鱼骨图)")}
                      value={localData.d4_root_cause || ""}
                      onChange={(e) => setLocalData({ ...localData, d4_root_cause: e.target.value })}
                      onBlur={() => handleUpdate("d4_root_cause", localData.d4_root_cause)}
                    />
                  </Form.Item>
                </Form>
                <D4TextRedactionPreview reportId={id!} />
                <div id="r6-d4-review"><D4VerificationCard capaId={id!} canEdit={coreEditable} currentRootCause={localData.d4_root_cause}
                  canDeclareSource={agentTasks?.available && agentTasks.canStart && entryPhase !== 'draining'}
                  fmeaRefId={capa.fmea_ref_id ?? null} processStep={capa.d2_fact?.process_step} /></div>
              </>
            )}

            {capa.status === "D5_CORRECTION" && (
              <>
                <R6ReportAssistant reportId={capa.report_id} reportLabel={capa.document_no} step="d5"
                    productLine={capa.product_line_code} canStart={!!(coreEditable && agentTasks?.available && agentTasks.canStart && entryPhase !== "draining")}
                    onWritten={() => refreshWrittenFields("d5")} />
                {d5Field}
                <D5CorrectiveActions capaId={capa.report_id} canEdit={canEdit("capa")} />
                {entryPhase === "legacy" && <D5RecPanel
                  capaId={id!}
                  canAdopt={coreEditable}
                  beforeAdopt={async () => {
                    await handleUpdate("d5_correction", localData.d5_correction, true);
                  }}
                  onAdopted={() => refreshCapa()}
                />}
              </>
            )}

            {capa.status === "D6_VERIFICATION" && (
              <>
                <D6EffectivenessVerifications capaId={capa.report_id} canEdit={canEdit("capa")}
                  partNo={capa.part_no || capa.d2_fact?.part_no}
                  partRevision={capa.part_revision || capa.d2_fact?.part_revision} />
                <Form layout="vertical">
                  <Form.Item label={renderLabelWithDraft("d6", t("fields.d6Label", "效果验证"))}>
                    <TextArea
                      rows={4}
                      disabled={!canEdit('capa')}
                      aria-label={t("fields.d6Label", "效果验证")}
                      value={localData.d6_verification || ""}
                      onChange={(e) => setLocalData({ ...localData, d6_verification: e.target.value })}
                      onBlur={() => handleUpdate("d6_verification", localData.d6_verification)}
                    />
                  </Form.Item>
                </Form>
              </>
            )}

            {["D7_PREVENTION", "D7_COMPLETED", "D8_GATE_PENDING"].includes(capa.status) && (
              <>
                <Form layout="vertical">
                  <Form.Item label={renderLabelWithDraft("d7", t("fields.d7Label", "预防复发措施"))}>
                    <TextArea
                      rows={4}
                      disabled={localClosureEligible!==false || capa.status !== "D7_PREVENTION" || !canEdit('capa')}
                      value={localData.d7_prevention || ""}
                      onChange={(e) => setLocalData({ ...localData, d7_prevention: e.target.value })}
                      onBlur={() => handleUpdate("d7_prevention", localData.d7_prevention)}
                    />
                  </Form.Item>
                </Form>
                <Divider />
                <D7RecPanel
                  capaId={id!}
                  d5Correction={localData.d5_correction}
                  canAdopt={localClosureEligible===false && capa.status === "D7_PREVENTION" && canEdit('capa')}
                  canAutoFill={localClosureEligible===false && capa.status === "D7_PREVENTION" && canEdit('fmea')}
                  onConfirmationChange={(allConfirmed, unconfirmed) => {
                    setAllD7Confirmed(allConfirmed);
                    setD7UnconfirmedItems(unconfirmed);
                  }}
                />
              </>
            )}

            {capa.status === "D8_GATE_PENDING" && (
              <DocGatePanel
                capaId={id!}
                canEdit={canEdit("capa")}
                onAdvanced={() => refreshCapa()}
              />
            )}

            {capa.status === "D8_CLOSURE" && (
              <Form layout="vertical">
                <Form.Item label={t("outcome.supplement")}>
                  <TextArea
                    rows={4}
                    disabled={!canEdit('capa')}
                    data-e2e="capa-outcome-supplement-edit"
                    value={localData.d8_closure || ""}
                    onChange={(e) => setLocalData({ ...localData, d8_closure: e.target.value })}
                    onBlur={() => handleUpdate("d8_closure", localData.d8_closure)}
                  />
                </Form.Item>
              </Form>
            )}

            {capa.status === "ARCHIVED" && <Empty description={t("messages.reportArchived", "报告已归档")} />}
          </DataCard>}
        </Col>

        <Col xs={24} lg={8}>
          <DataCard title={t("detail.reportInfo", "报告信息")}>
            <p><Text strong style={{ color: "var(--qf-text-secondary)" }}>{t("detail.documentNo", "编号")}:</Text> <span style={{ fontFamily: "var(--qf-font-mono)" }}>{capa.document_no}</span></p>
            <p><Text strong style={{ color: "var(--qf-text-secondary)" }}>{t("detail.status", "状态")}:</Text> <span data-e2e="capa-status" data-testid="capa-status">{capa.status}</span></p>
            <p><Text strong style={{ color: "var(--qf-text-secondary)" }}>{t("detail.severity", "严重等级")}:</Text> <StatusBadge status={severityMap[capa.severity] || "warning"}>{capa.severity}</StatusBadge></p>
            <p><Text strong style={{ color: "var(--qf-text-secondary)" }}>{t("detail.dueDate", "期限")}:</Text> {capa.due_date || t("detail.notSet", "未设定")}</p>
            <p><Text strong style={{ color: "var(--qf-text-secondary)" }}>{t("detail.relatedFMEA", "关联 FMEA")}:</Text> {capa.fmea_ref_id || t("detail.notLinked", "未关联")}</p>
            <p data-e2e="capa-supplier-row">
              <Text strong style={{ color: "var(--qf-text-secondary)" }}>{t("detail.supplier", "关联供应商")}:</Text>{" "}
              {supplierEditable ? (
                <Select
                  data-e2e="capa-supplier-select"
                  allowClear
                  showSearch
                  filterOption={false}
                  style={{ minWidth: 220 }}
                  size="small"
                  placeholder={t("fields.supplierPlaceholder", "请选择供应商")}
                  value={capa.supplier_id || undefined}
                  onSearch={async (q) => {
                    const seq = ++supplierSearchSeq.current;
                    const request = requests.begin();
                    try {
                      const res = await listCapaSupplierOptions({
                        page_size: 50,
                        search: q?.trim() || undefined,
                      }, request.signal);
                      if (!request.current() || seq !== supplierSearchSeq.current) return;
                      setSuppliers(res.items);
                    } catch {
                      /* leave existing options */
                    } finally { request.finish(); }
                  }}
                  onFocus={async () => {
                    if (suppliers.length === 0) {
                      const request = requests.begin();
                      try {
                        const res = await listCapaSupplierOptions({ page_size: 50 }, request.signal);
                        if (!request.current()) return;
                        setSuppliers(res.items);
                      } catch {
                        /* leave empty */
                      } finally { request.finish(); }
                    }
                  }}
                  onChange={(val) => handleSupplierChange(val ?? null)}
                  options={suppliers.map((s) => ({
                    value: s.supplier_id,
                    label: `${s.supplier_no} - ${s.name}`,
                  }))}
                />
              ) : (
                <span data-e2e="capa-supplier-readonly">
                  {(() => {
                    if (!capa.supplier_id) return t("detail.notLinked", "未关联");
                    if (capa.supplier_no) {
                      return capa.supplier_name
                        ? `${capa.supplier_no} - ${capa.supplier_name}`
                        : capa.supplier_no;
                    }
                    const s = suppliers.find((x) => x.supplier_id === capa.supplier_id);
                    return s ? `${s.supplier_no} - ${s.name}` : capa.supplier_id;
                  })()}
                  {(supplierLocked || !!capa.supplier_risk_input) && capa.supplier_id && (
                    <Tag style={{ marginLeft: 8 }}>{t("detail.supplierLocked", "已锁定")}</Tag>
                  )}
                </span>
              )}
            </p>
            <p>
              <Text strong style={{ color: "var(--qf-text-secondary)" }}>{t("detail.relatedSCAR", "关联 SCAR")}:</Text>{" "}
              {capa.linked_scar ? (
                <a
                  data-e2e="capa-linked-scar"
                  onClick={() => navigate(`/scars/${capa.linked_scar!.scar_id}`)}
                  style={{ cursor: "pointer" }}
                >
                  {capa.linked_scar.scar_no} <Tag>{capa.linked_scar.status}</Tag>
                </a>
              ) : coreEditable &&
                !["D1_TEAM", "D2_DESCRIPTION"].includes(capa.status) ? (
                <Button data-e2e="capa-trigger-scar" size="small" onClick={openScarModal}>
                  {t("actions.triggerScar", "发起 SCAR")}
                </Button>
              ) : (
                t("detail.notLinked", "未关联")
              )}
            </p>
            {capa.supplier_risk_input && (
              <div style={{ marginBottom: 12 }}>
                <p style={{ marginBottom: 4 }}>
                  <Text strong style={{ color: "var(--qf-text-secondary)" }}>
                    {t("riskInput.related", "供应商风险输入")}:
                  </Text>
                </p>
                <SupplierRiskInputCard
                  input={capa.supplier_risk_input}
                  canEdit={canEdit("capa") && canEdit("supplier_risk")}
                  onConfirm={async (confirmed) => {
                    if (!id || !credentialsCurrent()) return;
                    const request = requests.begin();
                    try {
                      await confirmRepeat(id, confirmed, request.signal);
                      if (!request.current()) return;
                      await refreshCapa();
                      if (!request.current()) return;
                      message.success(t("riskInput.confirmSuccess", "复发确认已保存"));
                    } catch {
                      if (request.current()) message.error(t("riskInput.confirmFailed", "复发确认失败"));
                    } finally { request.finish(); }
                  }}
                />
              </div>
            )}
            {capa.lateral_diffusion && (
              <LateralDiffusionCard
                projection={capa.lateral_diffusion}
                canEdit={canEdit("capa")}
                onRerun={handleLateralRerun}
                rerunLoading={lateralRerunLoading}
              />
            )}
            <LateralDiffusionModal
              open={lateralModalOpen}
              projection={capa.lateral_diffusion || null}
              onDecide={handleLateralDecide}
              loading={lateralLoading}
            />
            <p><Text strong style={{ color: "var(--qf-text-secondary)" }}>{t("detail.createdAt", "创建时间")}:</Text> {formatDateTime(capa.created_at)}</p>
          </DataCard>

          {isKnowledgeStatus && (
            <div data-e2e="capa-knowledge-card" style={{ marginTop: 16 }}>
              <DataCard title={t("knowledge.title", "知识库沉淀")}>
                {knowledgeError && (
                  <Alert
                    type="error"
                    showIcon
                    style={{ marginBottom: 12 }}
                    message={knowledgeError}
                    data-e2e="capa-knowledge-error"
                  />
                )}
                {knowledgeLoading ? (
                  <Spin size="small" />
                ) : knowledgeLoadError ? (
                  <div data-e2e="capa-knowledge-load-error">
                    <Alert
                      type="error"
                      showIcon
                      style={{ marginBottom: 12 }}
                      message={knowledgeLoadError}
                    />
                    <Button
                      size="small"
                      icon={<ReloadOutlined />}
                      loading={knowledgeLoading}
                      onClick={() => capa && void loadKnowledgeEntry(capa)}
                      data-e2e="capa-knowledge-reload"
                    >
                      {t("knowledge.reload", "重新加载")}
                    </Button>
                  </div>
                ) : knowledgeEntry ? (
                  <div data-e2e="capa-knowledge-entry">
                    <p>
                      <Text strong style={{ color: "var(--qf-text-secondary)" }}>
                        {t("knowledge.summary", "经验摘要")}:
                      </Text>{" "}
                      {knowledgeEntry.lesson_summary || t("knowledge.summaryEmpty", "（暂无摘要）")}
                    </p>
                    <p>
                      <Text strong style={{ color: "var(--qf-text-secondary)" }}>
                        {t("knowledge.embeddingStatus", "向量状态")}:
                      </Text>{" "}
                      <Tag
                        color={embeddingStatusColor(knowledgeEntry.embedding_status)}
                        data-e2e="capa-knowledge-embedding-status"
                      >
                        {embeddingStatusLabel(knowledgeEntry.embedding_status)}
                      </Tag>
                    </p>
                    {knowledgeEntry.tags?.length > 0 && (
                      <p>
                        <Text strong style={{ color: "var(--qf-text-secondary)" }}>
                          {t("knowledge.tags", "标签")}:
                        </Text>{" "}
                        {knowledgeEntry.tags.map((tag) => (
                          <Tag key={tag}>{tag}</Tag>
                        ))}
                      </p>
                    )}
                    {canEdit("capa") && (
                      <Button
                        size="small"
                        icon={<ReloadOutlined />}
                        loading={knowledgeResinking}
                        onClick={handleResinkKnowledge}
                        data-e2e="capa-knowledge-resink"
                      >
                        {t("knowledge.resink", "重新沉淀")}
                      </Button>
                    )}
                  </div>
                ) : (
                  <div data-e2e="capa-knowledge-missing">
                    <Alert
                      type="warning"
                      showIcon
                      style={{ marginBottom: 12 }}
                      message={t("knowledge.missing", "尚未沉淀知识条目")}
                    />
                    {canEdit("capa") && (
                      <Button
                        size="small"
                        type="primary"
                        icon={<ReloadOutlined />}
                        loading={knowledgeResinking}
                        onClick={handleResinkKnowledge}
                        data-e2e="capa-knowledge-resink"
                      >
                        {t("knowledge.resink", "重新沉淀")}
                      </Button>
                    )}
                  </div>
                )}
              </DataCard>
            </div>
          )}

          {linkModal && coreEditable && (
            <DataCard title={t("fmea.selectTitle", "选择关联的 FMEA")} style={{ marginTop: 16 }}>
              <Select
                showSearch
                style={{ width: "100%" }}
                placeholder={t("fmea.searchPlaceholder", "搜索 FMEA 文档")}
                filterOption={(input, option) =>
                  (option?.label as string)?.toLowerCase().includes(input.toLowerCase())
                }
                options={fmeas.map((f) => ({
                  value: f.fmea_id,
                  label: `${f.document_no} - ${f.title}`,
                }))}
                onChange={(val) => handleLinkFMEA(val)}
              />
              <Button style={{ marginTop: 8 }} onClick={() => setLinkModal(false)}>{tc("actions.cancel", "取消")}</Button>
            </DataCard>
          )}
        </Col>
      </Row>

      <Modal
        title={t("d7.skipDialogTitle", "⚠️ 以下 FMEA 节点尚未确认")}
        open={d7SkipDialogOpen && coreEditable && capa.status === "D7_PREVENTION" && localClosureEligible===false}
        onOk={()=>handleD7SkipConfirm(d7SkipIntent)}
        onCancel={() => {d7SkipIntentRef.current=null;setD7SkipIntent(null);setD7SkipDialogOpen(false);}}
        okText={t("d7.skipConfirm", "确认跳过并推进")}
        cancelText={tc("actions.cancel", "取消")}
        width={600}
      >
        <p>{t("d7.skipDialogDescription", "以下推荐的 FMEA 节点尚未标记为「已更新」或「无需更新」：")}</p>
        <ul>
          {d7UnconfirmedItems.map((item) => (
            <li key={item.failure_mode_node_id}>
              {item.failure_mode_name}
              {item.failure_cause_node_id && ` (${t("d7.causeLabel", "原因")}: ${item.failure_cause_node_id})`}
            </li>
          ))}
        </ul>
        <p>{t("d7.skipReasonLabel", "如需跳过，请填写理由（可选）：")}</p>
        <Input.TextArea
          rows={3}
          placeholder={t("d7.skipReasonPlaceholder", "跳过理由（可选）")}
          value={d7SkipReasons["__global__"] || ""}
          onChange={(e) =>
            setD7SkipReasons({ ...d7SkipReasons, __global__: e.target.value })
          }
        />
      </Modal>

      {canAssessSimilarRisk && manualLateralOpen && _user?.user_id && (
        <ManualLateralAssessmentModal capaId={capa.report_id} userId={_user.user_id}
          onClose={() => setManualLateralOpen(false)} />
      )}
      <Modal
        open={rejectDialogOpen}
        title={t("reject.title", "驳回 8D")}
        onCancel={() => { setRejectDialogOpen(false); setRejectReason(""); }}
        onOk={handleRejectSubmit}
        okText={t("reject.confirm", "驳回")}
        confirmLoading={decisionBusy}
        okButtonProps={{ danger: true, disabled: !decisionReady || !rejectReason.trim() }}
        cancelText={tc("actions.cancel", "取消")}
      >
        <Input.TextArea
          value={rejectReason}
          onChange={(e) => setRejectReason(e.target.value)}
          placeholder={t("reject.reasonPlaceholder", "请填写驳回理由（必填）")}
          rows={4}
          data-e2e="capa-reject-reason"
        />
      </Modal>

      <Modal
        title={t("scar.modalTitle", "从 8D 发起 SCAR")}
        open={scarModalOpen && coreEditable}
        onCancel={() => {
          setScarModalOpen(false);
          scarForm.resetFields();
        }}
        onOk={handleTriggerScar}
        confirmLoading={scarSubmitting}
        okText={t("actions.triggerScar", "发起 SCAR")}
        cancelText={tc("actions.cancel", "取消")}
        destroyOnHidden
        width={640}
      >
        <Form form={scarForm} layout="vertical">
          <Form.Item
            name="supplier_id"
            label={t("scar.supplier", "供应商")}
            rules={[{ required: true, message: t("scar.supplierRequired", "请选择供应商") }]}
          >
            <Select
              showSearch
              filterOption={false}
              placeholder={t("scar.supplier", "供应商")}
              onSearch={async (search) => {
                const request = requests.begin();
                try {
                  const res = await listCapaSupplierOptions({ search, page_size: 20 }, request.signal);
                  if (request.current()) setSuppliers(res.items);
                } catch { /* retain options */ } finally { request.finish(); }
              }}
              options={suppliers.map((s) => ({
                value: s.supplier_id,
                label: `${s.supplier_no} - ${s.name}`,
              }))}
            />
          </Form.Item>
          <Form.Item
            name="description"
            label={t("scar.description", "问题描述")}
            rules={[{ required: true, message: t("scar.descriptionRequired", "请输入问题描述") }]}
          >
            <TextArea rows={5} />
          </Form.Item>
          <Form.Item name="requested_action" label={t("scar.requestedAction", "要求措施")}>
            <TextArea rows={2} />
          </Form.Item>
          <Form.Item name="due_date" label={t("scar.dueDate", "到期日")}>
            <DatePicker style={{ width: "100%" }} />
          </Form.Item>
          <Form.Item name="affected_batches" label={t("scar.affectedBatches", "受影响批次")}>
            <Select
              mode="tags"
              tokenSeparators={[",", "\n"]}
              placeholder={t("scar.affectedBatchesPlaceholder", "输入批次号后回车添加")}
              open={false}
            />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        open={reviewReport !== null}
        title={t("capa:ppt.reviewReport")}
        onCancel={() => setReviewReport(null)}
        footer={null}
      >
        {reviewReport && (
          <>
            <h4>{t("capa:ppt.issues")}</h4>
            <ul>{(reviewReport.issues || []).map((i: string, idx: number) => <li key={idx}>{i}</li>)}</ul>
            <h4>{t("capa:ppt.suggestions")}</h4>
            <ul>{(reviewReport.suggestions || []).map((s: string, idx: number) => <li key={idx}>{s}</li>)}</ul>
          </>
        )}
      </Modal>

      <Modal open={manualConflict !== null} title="材料已更新，请核对差异"
        okText="核对后保存我的输入" cancelText="保留输入，稍后处理" confirmLoading={conflictBusy}
        onOk={() => void confirmManualConflict()} onCancel={() => setManualConflict(null)}>
        {manualConflict && <><Typography.Paragraph>当前已保存内容</Typography.Paragraph>
          <Typography.Paragraph style={{ whiteSpace: "pre-wrap" }}>{String(manualConflict.current[manualConflict.field as keyof CAPAReport] ?? "")}</Typography.Paragraph>
          <Typography.Paragraph>我的待保存输入</Typography.Paragraph>
          <Typography.Paragraph style={{ whiteSpace: "pre-wrap" }}>{String(manualConflict.input ?? "")}</Typography.Paragraph></>}
      </Modal>
      {coreEditable && (entryPhase === "legacy" || (!["D4_ROOT_CAUSE", "D5_CORRECTION"].includes(capa.status) && !["d4", "d5"].includes(draft?.step ?? ""))) && <AIDraftPreview
        open={previewOpen}
        content={draft?.content || ""}
        onClose={() => {
          setPreviewOpen(false);
          clear();
        }}
        onReplace={handleReplace}
        onAppend={handleAppend}
      />}
      <LessonsLearnedModal
        open={lessonsModalOpen}
        loading={lessonsLoading}
        data={lessonsData}
        onClose={() => setLessonsModalOpen(false)}
        onViewDetail={(card) => {
          if (card.source_type === "fmea") {
            window.open(`/fmea/${card.source_id}`, "_blank");
          } else if (card.source_type === "capa") {
            window.open(`/capa/${card.source_id}`, "_blank");
          } else if (card.source_type === "audit") {
            const auditId = card.metadata?.audit_id;
            const category = card.metadata?.audit_category;
            if (auditId) {
              const path = category === "customer" ? `/customer-audits/${auditId}` : `/internal-audits/${auditId}`;
              window.open(path, "_blank");
            }
          }
        }}
      />
    </PageShell>
  );
}
