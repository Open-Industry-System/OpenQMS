import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.database_text import DatabaseTextInput
from app.schemas.recommendation_stage import StageRunSchema
from app.state_machines.eightd_state import EightDState


class CAPAOrigin(DatabaseTextInput):
    kind: Literal["internal_incident", "iqc_inspection"]
    record_id: uuid.UUID | None = None
    document_no: str = Field(min_length=1, max_length=200)
    evidence_ref: str | None = Field(default=None, max_length=500)


class CAPACreate(DatabaseTextInput):
    title: str
    document_no: str
    severity: str = "general"
    due_date: date | None = None
    product_line_code: str = "DC-DC-100"
    supplier_id: uuid.UUID | None = None
    origin: CAPAOrigin | None = None
    part_no: str | None = Field(default=None, max_length=100)
    part_revision: str | None = Field(default=None, max_length=80)
    lot_no: str | None = Field(default=None, max_length=100)


class CAPAConfirmNoAffected(DatabaseTextInput):
    # R6 passes the manual decision expectation as sibling fields.
    model_config = ConfigDict(extra="allow")

    reason: str | None = Field(default=None, max_length=2000)


class CAPAUpdate(DatabaseTextInput):
    expected_entry_epoch: int | None = None
    expected_material_version: str | None = None
    title: str | None = None
    d1_team: list[dict] | None = None
    d2_description: str | None = None
    d3_interim: str | None = None
    d4_root_cause: str | None = None
    d5_correction: str | None = None
    d6_verification: str | None = None
    d7_prevention: str | None = None
    d8_closure: str | None = None
    severity: str | None = None
    due_date: date | None = None
    fmea_ref_id: uuid.UUID | None = None
    fmea_node_id: str | None = None
    product_line_code: str | None = None
    supplier_id: uuid.UUID | None = None
    d2_fact: dict | None = None
    revision_reason: str | None = Field(default=None, max_length=2000)


class CAPATriggerScarRequest(DatabaseTextInput):
    supplier_id: uuid.UUID
    description: str | None = None
    requested_action: str | None = None
    due_date: date | None = None
    affected_batches: list[str] | None = None  # None = use D3; [] = clear
    existing_scar_id: uuid.UUID | None = None


class LinkedScarSchema(BaseModel):
    scar_id: uuid.UUID
    scar_no: str
    status: str
    supplier_id: uuid.UUID


class ConfirmRepeatRequest(BaseModel):
    repeat_confirmed: bool


class SupplierRiskInputProjection(BaseModel):
    input_id: uuid.UUID
    status: str
    repeat_suggested: bool | None
    repeat_detection_status: str
    repeat_confirmed: bool | None
    matched_capa_nos: list[str]
    evaluated_risk_level: str | None
    evaluated_risk_score: float | None
    evaluated_at: datetime | None = None
    linked_alert: dict | None = None

    model_config = {"from_attributes": True}


class CAPAResponse(BaseModel):
    entry_phase: str = "legacy"
    entry_epoch: int = 0
    material_version: str | None = None
    report_id: uuid.UUID
    document_no: str
    title: str
    product_line_code: str
    status: str
    severity: str
    d1_team: list | None = None
    d2_description: str | None = None
    d3_interim: str | None = None
    d4_root_cause: str | None = None
    d5_correction: str | None = None
    d6_verification: str | None = None
    d7_prevention: str | None = None
    d8_closure: str | None = None
    fmea_ref_id: uuid.UUID | None = None
    fmea_node_id: str | None = None
    due_date: date | None = None
    created_by: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime
    d4_retry_count: int = 0  # P1-3: D4 验证回退计数，API/e2e 可观察
    closure_version: int | None = None
    previous_report_id: uuid.UUID | None = None
    previous_closures: list[dict] = Field(default_factory=list)
    supplier_id: uuid.UUID | None = None
    supplier_no: str | None = None
    supplier_name: str | None = None
    scar_ref_id: uuid.UUID | None = None
    source_finding_id: uuid.UUID | None = None
    part_no: str | None = None
    part_revision: str | None = None
    lot_no: str | None = None
    sources: list[dict] = Field(default_factory=list)
    d2_fact: dict | None = None
    d2_fact_history: list[dict] = Field(default_factory=list)
    linked_scar: LinkedScarSchema | None = None
    d3_affected_lots: list[str] = []
    submission_status: str | None = None
    supplier_risk_input: SupplierRiskInputProjection | None = None
    lateral_diffusion: dict | None = None

    model_config = {"from_attributes": True}


class CAPAAdvanceResponse(BaseModel):
    capa: CAPAResponse
    warning: str | None = None

    model_config = {"from_attributes": True}


class CAPAListResponse(BaseModel):
    items: list[CAPAResponse]
    total: int
    page: int
    page_size: int


class D7Recommendation(BaseModel):
    fmea_id: uuid.UUID | None = None
    fmea_document_no: str | None = None
    failure_mode_node_id: str  # FMEA 命中为节点 id；规则引擎兜底为合成 key（rule:<hash>）
    failure_mode_name: str | None = None
    failure_cause_node_id: str | None = None
    failure_cause_name: str | None = None
    prevention_control_node_id: str | None = None
    prevention_control_name: str | None = None
    match_source: str  # "linked" | "keyword" | "rule"
    match_reason: str
    related_d4_keywords: list[str] = []
    suggested_prevention: str | None = None


class D7RecommendationResponse(BaseModel):
    recommendations: list[D7Recommendation]


class D4Recommendation(BaseModel):
    capture_id: uuid.UUID | None = None
    failure_cause_node_id: str | None = None
    failure_cause_name: str
    failure_cause_desc: str | None = None
    failure_mode_node_id: str | None = None
    failure_mode_name: str | None = None
    fmea_document_no: str | None = None
    fmea_id: str | None = None
    match_source: str  # "linked" | "keyword" | "rule" | "fmea_graph" | "semantic_search" | "historical_capa" | "knowledge_entry" | "llm"
    match_reason: str
    related_d2_keywords: list[str] = []
    confidence: float = 0.5
    # --- 新增字段（可选，历史 CAPA 来源标识） ---
    source_capa_id: str | None = None
    source_capa_document_no: str | None = None
    source_product_line_code: str | None = None
    # --- 知识库条目来源标识 ---
    source_knowledge_entry_id: str | None = None
    stage_index: int | None = None
    # --- AP / S/O/D provenance（FMEA 命中时来自 FailureMode 节点；规则引擎兜底仅 AP=M） ---
    ap: str | None = None
    severity: int | None = None
    occurrence: int | None = None
    detection: int | None = None


class D4RecommendationResponse(BaseModel):
    items: list[D4Recommendation]
    stages: list[StageRunSchema] = []


class D5ExistingControl(BaseModel):
    capture_id: uuid.UUID | None = None
    failure_mode_node_id: str | None = None
    failure_mode_name: str | None = None
    failure_cause_node_id: str | None = None
    failure_cause_name: str | None = None
    control_node_id: str
    control_name: str
    control_type: str  # "prevention" | "detection"
    match_source: str
    match_reason: str
    fmea_id: str | None = None
    fmea_document_no: str | None = None
    stage_index: int | None = None
    # --- AP / S/O/D provenance ---
    ap: str | None = None
    severity: int | None = None
    occurrence: int | None = None
    detection: int | None = None


class D5GeneralSuggestion(BaseModel):
    capture_id: uuid.UUID | None = None
    content: str
    category: str  # "预防措施" | "探测措施" | "纠正措施"
    basis: str
    confidence: float
    match_reason: str | None = None
    # --- 新增字段（可选，历史 CAPA 来源标识） ---
    match_source: str | None = None
    source_capa_id: str | None = None
    source_capa_document_no: str | None = None
    # --- 知识库条目来源标识 ---
    source_knowledge_entry_id: str | None = None
    stage_index: int | None = None
    # --- AP / S/O/D provenance ---
    ap: str | None = None
    severity: int | None = None
    occurrence: int | None = None
    detection: int | None = None


class D5RecommendationResponse(BaseModel):
    existing_controls: list[D5ExistingControl]
    general_suggestions: list[D5GeneralSuggestion]
    stages: list[StageRunSchema] = []


class AdvanceRequest(BaseModel):
    expected_outcome_revision: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    expected_review_round_id: uuid.UUID | None = None
    target_state: EightDState | None = None   # 显式；None = 线性 next（D1→D6→D7_PREVENTION、D8→ARCHIVED）
    reject_reason: str | None = None          # target=D7_PREVENTION（自 D8_APPROVAL_PENDING）时必填
    closure_conclusion: str | None = Field(default=None, max_length=8000)
    d7_skip_reasons: list[dict] | None = None  # 不变
