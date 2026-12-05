import uuid
from datetime import date, datetime
from typing import Annotated, List, Literal

from pydantic import AliasChoices, BaseModel, Field, StringConstraints, field_validator, model_validator

EvidenceText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]

# ─── Supplier ───

class SupplierCreate(BaseModel):
    name: str
    short_name: str
    contact_name: str | None = None
    contact_phone: str | None = None
    contact_email: str | None = None
    address: str | None = None
    product_scope: str | None = None
    unified_credit_code: str | None = Field(default=None, max_length=30)
    external_supplier_code: str | None = Field(default=None, max_length=100)
    manufacturing_site: str | None = Field(default=None, max_length=255)

    @field_validator("name", "short_name")
    @classmethod
    def not_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("must not be empty")
        return v.strip()


class SupplierUpdate(BaseModel):
    name: str | None = None
    short_name: str | None = None
    contact_name: str | None = None
    contact_phone: str | None = None
    contact_email: str | None = None
    address: str | None = None
    product_scope: str | None = None
    audit_plan_id: uuid.UUID | None = None
    manufacturing_site: str | None = Field(default=None, max_length=255)
    change_reason: EvidenceText | None = None

    @field_validator("name", "short_name")
    @classmethod
    def not_empty(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if not v.strip():
            raise ValueError("must not be empty")
        return v.strip()


class SupplierSupplyScope(BaseModel):
    manufacturing_site: EvidenceText
    receiving_factory_id: uuid.UUID
    product_line_code: EvidenceText
    part_no: EvidenceText
    part_revision: EvidenceText
    customer_name: EvidenceText
    effective_from: date
    effective_to: date

    @model_validator(mode="after")
    def validate_window(self):
        if self.effective_to < self.effective_from:
            raise ValueError("批准截止日期不能早于生效日期")
        return self


class SupplierEligibilityQuery(BaseModel):
    manufacturing_site: EvidenceText | None = None
    receiving_factory_id: uuid.UUID | None = None
    product_line_code: EvidenceText | None = None
    part_no: EvidenceText | None = None
    part_revision: EvidenceText | None = None
    customer_name: EvidenceText | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    as_of: date | None = None
    usage: Literal["mass_production"] | None = None


class SupplierSelectionEvidence(BaseModel):
    procurement_review: EvidenceText
    quality_review: EvidenceText
    delivery_review: EvidenceText
    capacity_review: EvidenceText
    supply_continuity_review: EvidenceText


class SupplierSelectionRequest(BaseModel):
    approval_scope: SupplierSupplyScope
    supplier_selection: SupplierSelectionEvidence


class SupplierRequiredCertification(BaseModel):
    cert_id: uuid.UUID
    manufacturing_site: EvidenceText
    activity_scope: EvidenceText | None = None


class SupplierAdmissionRequest(BaseModel):
    approval_scope: SupplierSupplyScope
    supplier_selection: SupplierSelectionEvidence | None = None
    audit_plan_id: uuid.UUID | None = None
    second_party_audit_required: bool = True
    audit_exemption_ref: EvidenceText | None = None
    ppap_submission_id: uuid.UUID | None = None
    ppap_required: bool = True
    ppap_exemption_ref: EvidenceText | None = None
    customer_directed: bool = False
    designation_reference: EvidenceText | None = None
    designation_contract_ref: EvidenceText | None = None
    required_certifications: list[SupplierRequiredCertification] = Field(default_factory=list, max_length=30)


class SupplierSuspensionRequest(BaseModel):
    supply_scope: SupplierSupplyScope
    effective_at: datetime
    in_transit_disposition: EvidenceText

    @field_validator("effective_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.utcoffset() is None:
            raise ValueError("暂停生效时间需要明确时区")
        return value


class SupplierReinstatementRequest(BaseModel):
    model_config = {"extra": "forbid"}
    scar_id: uuid.UUID
    monitoring_plan: EvidenceText


class SupplierResponse(BaseModel):
    supplier_id: uuid.UUID
    factory_id: uuid.UUID
    supplier_no: str
    shared_profile_id: uuid.UUID | None = None
    unified_credit_code: str | None = None
    external_supplier_code: str | None = None
    manufacturing_site: str | None = None
    name: str
    short_name: str
    contact_name: str | None
    contact_phone: str | None
    contact_email: str | None
    address: str | None
    product_scope: str | None
    status: str
    audit_plan_id: uuid.UUID | None
    reject_reason: str | None
    approval_scope: SupplierSupplyScope | None = None
    proposed_scope: SupplierSupplyScope | None = None
    approval: dict | None = None
    pending_changes: list[dict] = Field(default_factory=list)
    suspension: dict | None = None
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class SupplierListResponse(BaseModel):
    items: list[SupplierResponse]
    total: int
    page: int
    page_size: int


# ─── Certification ───

class CertificationVerification(BaseModel):
    manufacturing_site: EvidenceText | None = None
    activity_scope: EvidenceText | None = None
    verification_status: Literal["pending", "verified", "revoked"] | None = Field(
        default=None, validation_alias=AliasChoices("verification_status", "status"),
    )
    verification_ref: EvidenceText | None = None
    verification_reason: EvidenceText | None = Field(default=None, validation_alias=AliasChoices("verification_reason", "reason"))
    verification_effective_date: date | None = Field(
        default=None, validation_alias=AliasChoices("verification_effective_date", "effective_date"),
    )

    def verification_fields(self) -> dict:
        return self.model_dump(mode="json", exclude_unset=True, include=set(CertificationVerification.model_fields))


class SupplierCertificationCreate(CertificationVerification):
    cert_type: str
    cert_no: str
    issued_by: str | None = None
    issue_date: date | None = None
    expiry_date: date | None = None
    file_url: str | None = None

    @field_validator("cert_type", "cert_no")
    @classmethod
    def not_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("must not be empty")
        return v.strip()


class SupplierCertificationUpdate(CertificationVerification):
    cert_type: str | None = None
    cert_no: str | None = None
    issued_by: str | None = None
    issue_date: date | None = None
    expiry_date: date | None = None
    file_url: str | None = None
    renewal_of: uuid.UUID | None = None

    @field_validator("cert_type", "cert_no")
    @classmethod
    def not_empty(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if not v.strip():
            raise ValueError("must not be empty")
        return v.strip()


class SupplierCertificationResponse(CertificationVerification):
    cert_id: uuid.UUID
    supplier_id: uuid.UUID
    cert_type: str
    cert_no: str
    issued_by: str | None
    issue_date: date | None
    expiry_date: date | None
    file_url: str | None
    created_at: datetime
    renewal_of: uuid.UUID | None = None

    @model_validator(mode="before")
    @classmethod
    def include_verification(cls, value):
        from app.models.supplier import SupplierCertification

        if isinstance(value, SupplierCertification):
            return dict(
                {key: getattr(value, key) for key in cls.model_fields if hasattr(value, key)},
                **(value.verification_data or {}),
            )
        return value

    model_config = {"from_attributes": True}


class SupplierCertificationListResponse(BaseModel):
    items: list[SupplierCertificationResponse]


# ─── Evaluation ───

class SupplierPenaltyEvent(BaseModel):
    event_id: EvidenceText
    kind: Literal["customer_disruption", "premium_freight"]
    status: Literal["confirmed", "pending", "not_attributable"]
    source_type: Literal["iqc", "scar"]
    source_id: uuid.UUID


class SupplierEvaluationCreate(BaseModel):
    eval_period: str = Field(min_length=1, max_length=20)
    eval_type: Literal["monthly", "quarterly", "annual", "event"]
    quality_score: float
    delivery_score: float
    service_score: float
    capa_count: int | None = Field(default=0, ge=0)
    finding_count: int | None = Field(default=0, ge=0)
    premium_freight_count: int | None = Field(default=0, ge=0)
    customer_disruption_count: int | None = Field(default=0, ge=0)
    notes: str | None = None
    next_action: EvidenceText | None = None
    status: Literal["draft", "pending_review"] = "draft"
    rule_version: Literal["SUP-V1"] = "SUP-V1"
    source_type: Literal["iqc", "scar"] | None = None
    source_id: uuid.UUID | None = None
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=120)
    approved: bool = False
    premium_freight_enabled: bool = True
    penalty_events: list[SupplierPenaltyEvent] | None = Field(default=None, max_length=100)

    @field_validator("quality_score", "delivery_score", "service_score")
    @classmethod
    def validate_score(cls, v: float) -> float:
        if v < 0 or v > 100:
            raise ValueError("score must be between 0 and 100")
        return v


class SupplierEvaluationResponse(BaseModel):
    eval_id: uuid.UUID
    supplier_id: uuid.UUID
    eval_period: str
    eval_type: str
    quality_score: float
    delivery_score: float
    service_score: float
    capa_count: int
    finding_count: int
    premium_freight_count: int
    customer_disruption_count: int
    capa_penalty: float
    finding_penalty: float
    premium_freight_penalty: float
    customer_disruption_penalty: float
    total_score: float
    grade: str
    notes: str | None
    next_action: str | None = None
    evaluated_by: uuid.UUID
    created_at: datetime
    status: Literal["legacy", "draft", "pending_review", "approved", "returned"] = "legacy"
    rule_version: str | None = None
    penalty_events: list[SupplierPenaltyEvent] | None = None
    version: int | None = None
    source_type: str | None = None
    source_id: uuid.UUID | None = None
    review_history: list["SupplierEvaluationReview"] = Field(default_factory=list)

    model_config = {"from_attributes": True}

    @classmethod
    def from_record(cls, record):
        return cls.model_validate(cls.model_validate(record).model_dump() | (record.review_data or {}))


class SupplierEvaluationReview(BaseModel):
    action: Literal["submit", "approve", "return"]
    actor_id: uuid.UUID
    decided_at: datetime
    reason: str | None = None


class SupplierEvaluationDecision(BaseModel):
    action: Literal["submit", "approve", "return"]
    version: int = Field(ge=1)
    reason: str | None = Field(default=None, max_length=500)


class SupplierEvaluationListResponse(BaseModel):
    items: list[SupplierEvaluationResponse]


# ─── Stats & Alerts ───

class SupplierStatsResponse(BaseModel):
    total_count: int
    pending_review_count: int
    approved_count: int
    cert_expiry_30d_count: int


class SupplierExpiryAlertResponse(BaseModel):
    cert_id: uuid.UUID
    supplier_id: uuid.UUID
    supplier_name: str
    supplier_short_name: str
    cert_type: str
    cert_no: str
    expiry_date: date
    days_remaining: int


# ─── PPAP (DEPRECATED) ───
# 这些旧 PPAP schema 已被 schemas/ppap.py 取代，保留以兼容已有模型引用。
# 新 PPAP 模块请使用 schemas/ppap.py。
# DEPRECATED: 迁移至 schemas/ppap.py

class PPAPElementCreate(BaseModel):
    element_no: int
    element_name: str
    status: str = "pending"
    notes: str | None = None
    sort_order: int = 0


class PPAPElementResponse(BaseModel):
    element_id: uuid.UUID
    submission_id: uuid.UUID
    element_no: int
    element_name: str
    status: str
    notes: str | None
    sort_order: int

    model_config = {"from_attributes": True}


class PPAPSubmissionCreate(BaseModel):
    part_no: str
    part_name: str
    submission_level: int
    submission_date: date | None = None
    notes: str | None = None
    elements: list[PPAPElementCreate] = []


class PPAPSubmissionResponse(BaseModel):
    submission_id: uuid.UUID
    supplier_id: uuid.UUID
    part_no: str
    part_name: str
    submission_level: int
    submission_date: date | None
    status: str
    approved_by: uuid.UUID | None
    approved_at: datetime | None
    notes: str | None
    elements: list[PPAPElementResponse] = []
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class PPAPSubmissionListResponse(BaseModel):
    items: list[PPAPSubmissionResponse]


# DEPRECATED: 以下 SCAR schemas 已被 app.schemas.scar 替代，保留仅供 trigger-scar 兼容，后续清理
# ─── SCAR ───

class SCARCreate(BaseModel):
    source_type: str
    source_id: uuid.UUID | None = None
    description: str
    requested_action: str | None = None
    issued_date: date | None = None
    due_date: date | None = None


class SCARUpdate(BaseModel):
    supplier_response: str | None = None
    status: str | None = None


class SCARResponse(BaseModel):
    scar_id: uuid.UUID
    scar_no: str
    supplier_id: uuid.UUID
    source_type: str
    source_id: uuid.UUID | None
    description: str
    requested_action: str | None
    supplier_response: str | None
    status: str
    issued_by: uuid.UUID | None
    issued_date: date | None
    due_date: date | None
    closed_date: date | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class SCARListResponse(BaseModel):
    items: list[SCARResponse]


# ─── IQC ───

class IqcInspectionCreate(BaseModel):
    part_no: str | None = None
    part_name: str | None = None
    lot_no: str | None = None
    lot_qty: int | None = None
    sample_qty: int | None = None
    inspection_result: str = "pending"
    defect_qty: int = 0
    defect_description: str | None = None
    linked_capa_id: uuid.UUID | None = None
    inspection_date: date | None = None
    inspected_by: uuid.UUID | None = None


class IqcInspectionUpdate(BaseModel):
    part_no: str | None = None
    part_name: str | None = None
    lot_no: str | None = None
    lot_qty: int | None = None
    sample_qty: int | None = None
    inspection_result: str | None = None
    defect_qty: int | None = None
    defect_description: str | None = None
    linked_capa_id: uuid.UUID | None = None
    inspection_date: date | None = None
    inspected_by: uuid.UUID | None = None


class IqcInspectionResponse(BaseModel):
    inspection_id: uuid.UUID
    inspection_no: str
    supplier_id: uuid.UUID
    part_no: str | None
    part_name: str | None
    lot_no: str | None
    lot_qty: int | None
    sample_qty: int | None
    inspection_result: str
    defect_qty: int
    defect_description: str | None
    linked_capa_id: uuid.UUID | None
    inspection_date: date | None
    inspected_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class IqcInspectionListResponse(BaseModel):
    items: list[IqcInspectionResponse]
    total: int
    page: int
    page_size: int


# ─── Quality Dashboard ───

class SupplierReceiptMetrics(BaseModel):
    received_qty: int | None = None
    confirmed_nonconforming_qty: int | None = None
    sample_qty: int | None = None
    sample_nonconformance_rate: float | None = None
    batch_outcomes: dict[str, int] = Field(default_factory=dict)


class QualityKPI(SupplierReceiptMetrics):
    total_suppliers: int
    overall_ppm: float | None
    batch_acceptance_rate: float | None
    open_scar_count: int
    issued_scar_count: int = 0
    overdue_scar_count: int = 0


class PPMTrendPoint(BaseModel):
    month: str
    ppm: float | None


class GradeDistribution(BaseModel):
    A: int
    B: int
    C: int
    D: int


class SupplierRankingItem(SupplierReceiptMetrics):
    supplier_id: uuid.UUID
    supplier_no: str
    name: str
    grade: str
    ppm: float | None
    batch_acceptance_rate: float | None
    delivery_rate: float | None
    on_time_lines: int | None = None
    due_lines: int = 0
    open_scar_count: int

    model_config = {"from_attributes": True}


class QualityDashboardResponse(BaseModel):
    kpi: QualityKPI
    ppm_trend: List[PPMTrendPoint]
    grade_distribution: GradeDistribution
    ranking: List[SupplierRankingItem]


class SupplierQualityStats(SupplierReceiptMetrics):
    grade: str
    evaluation_id: uuid.UUID | None = None
    eval_period: str | None = None
    rule_version: str | None = None
    total_score: float
    quality_score: float
    delivery_score: float
    delivery_rate: float | None = None
    on_time_lines: int | None = None
    due_lines: int = 0
    service_score: float
    ppm: float | None
    batch_acceptance_rate: float | None
    total_inspections: int
    accepted_count: int
    scar_count: int
    open_scar_count: int


class SupplierReceiptEvidence(BaseModel):
    source_inspection_id: uuid.UUID
    inspection_no: str
    part_no: str | None
    lot_no: str | None
    inspection_date: date
    received_quantity: int | None
    sample_qty: int | None
    sample_defect_quantity: int | None
    confirmed_defect_quantity: int | None
    sample_defect_rate: float | None
    outcome: Literal["accepted", "rejected", "concession", "pending"]
    amended: bool = False


class SupplierQualityDetailResponse(BaseModel):
    supplier: SupplierResponse
    stats: SupplierQualityStats
    ppm_trend: List[PPMTrendPoint]
    acceptance_trend: List[dict]
    receipts: list[SupplierReceiptEvidence] = Field(default_factory=list)
    delivery_lines: list["SupplierDeliveryEvidence"] = Field(default_factory=list)


class SupplierDeliveryEvidence(BaseModel):
    source_po_id: uuid.UUID
    po_number: str
    line_number: str
    due_date: date
    actual_delivery_date: date | None
    required_quantity: float | None
    received_quantity: float | None
    status: Literal["on_time", "late", "pending_evidence", "cancelled_approved"]


class SupplierCompareItem(BaseModel):
    supplier_id: uuid.UUID
    name: str
    supplier_no: str
    grade: str
    ppm: float | None
    batch_acceptance_rate: float | None
    delivery_rate: float | None
    on_time_lines: int | None = None
    due_lines: int = 0
    open_scar_count: int
    quality_score: float
    delivery_score: float
    service_score: float
    eval_period: str | None = None
    rule_version: str | None = None
    part_no: str | None = None
    source_inspections: list[uuid.UUID] = Field(default_factory=list)

    model_config = {"from_attributes": True}


class SupplierCompareResponse(BaseModel):
    suppliers: List[SupplierCompareItem]
    ppm_trends: dict
