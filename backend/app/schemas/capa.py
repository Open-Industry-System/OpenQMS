import uuid
from datetime import date, datetime

from pydantic import BaseModel, Field

from app.schemas.recommendation_stage import StageRunSchema
from app.state_machines.eightd_state import EightDState


class CAPACreate(BaseModel):
    title: str
    document_no: str
    severity: str = "general"
    due_date: date | None = None
    product_line_code: str = "DC-DC-100"
    supplier_id: uuid.UUID | None = None


class CAPAUpdate(BaseModel):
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


class CAPATriggerScarRequest(BaseModel):
    supplier_id: uuid.UUID
    description: str | None = None
    requested_action: str | None = None
    due_date: date | None = None
    affected_batches: list[str] | None = None  # None = use D3; [] = clear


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
    d4_retry_count: int = 0  # P1-3: D4 D4 verification rollback count, observable via API/e2e
    supplier_id: uuid.UUID | None = None
    supplier_no: str | None = None
    supplier_name: str | None = None
    scar_ref_id: uuid.UUID | None = None
    linked_scar: LinkedScarSchema | None = None
    d3_affected_lots: list[str] = []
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
    failure_mode_node_id: str  # FMEA node id for FMEA hits; synthetic key (rule:<hash>) for rule-engine fallbacks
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
    # --- new fields (optional, historical CAPA source identifiers) ---
    source_capa_id: str | None = None
    source_capa_document_no: str | None = None
    source_product_line_code: str | None = None
    # --- knowledge entry source identifiers ---
    source_knowledge_entry_id: str | None = None
    stage_index: int | None = None
    # --- AP / S/O/D provenance(from the FailureMode node on FMEA hits; rule-engine fallback only AP=M) ---
    ap: str | None = None
    severity: int | None = None
    occurrence: int | None = None
    detection: int | None = None


class D4RecommendationResponse(BaseModel):
    items: list[D4Recommendation]
    stages: list[StageRunSchema] = []


class D5ExistingControl(BaseModel):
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
    content: str
    category: str  # "preventive" | "detection" | "corrective"
    basis: str
    confidence: float
    match_reason: str | None = None
    # --- new fields (optional, historical CAPA source identifiers) ---
    match_source: str | None = None
    source_capa_id: str | None = None
    source_capa_document_no: str | None = None
    # --- knowledge entry source identifiers ---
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
    target_state: EightDState | None = None   # explicit; None = linear next (D1->D6->D7_PREVENTION, D8->ARCHIVED)
    reject_reason: str | None = None          # target=D7_PREVENTIONrequired when coming from D8_APPROVAL_PENDING
    d7_skip_reasons: list[dict] | None = None  # unchanged
