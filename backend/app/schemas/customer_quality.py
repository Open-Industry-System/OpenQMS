import uuid
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, Field, StringConstraints, field_validator

from app.schemas.complaint_evidence import (
    ApprovedFMEAReference, ComplaintClosure, ComplaintDuplicateReview, ComplaintEvidence, ComplaintPreviousClosure,
    ComplaintReopening, ComplaintReply, ComplaintReplySchedule, ComplaintShipmentNotice, ComplaintSource,
    ComplaintSourceRequest, Explanation, Reference,
)
from app.schemas.rma_evidence import (
    RMAAnalysis, RMAAuthorization, RMAAuthorizationRequest, RMACompensation, RMADisposition, RMADispositionApproval,
    RMAFormalClosure, RMAInventoryState, RMALabTransfer, RMAQuarantine, RMAReceipt, RMAResponsibility, RMAUnit,
)

VALID_CATEGORIES = {"safety", "function", "appearance", "delivery"}
VALID_SEVERITIES = {"致命", "严重", "一般", "轻微"}
VALID_COMPLAINT_STATUSES = {"open", "investigating", "responded", "closed", "cancelled"}
VALID_RMA_STATUSES = {"open", "analysis", "action_pending", "closed", "cancelled"}
VALID_RESPONSIBILITIES = {"supplier", "internal", "transport", "customer_misuse", "unknown"}


class CustomerCreate(BaseModel):
    customer_code: str
    name: str
    segment: str | None = None
    contact_name: str | None = None
    contact_email: str | None = None
    contact_phone: str | None = None
    csr_list: list | None = None
    ppm_target: float | None = None
    annual_shipment_qty: int | None = None
    notes: str | None = None


class CustomerUpdate(BaseModel):
    customer_code: str | None = None
    name: str | None = None
    segment: str | None = None
    contact_name: str | None = None
    contact_email: str | None = None
    contact_phone: str | None = None
    csr_list: list | None = None
    ppm_target: float | None = None
    annual_shipment_qty: int | None = None
    notes: str | None = None


class CustomerResponse(BaseModel):
    customer_id: uuid.UUID
    customer_code: str
    name: str
    segment: str | None
    contact_name: str | None
    contact_email: str | None
    contact_phone: str | None
    csr_list: list | None
    ppm_target: float | None
    annual_shipment_qty: int | None
    notes: str | None
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class CustomerListResponse(BaseModel):
    items: list[CustomerResponse]
    total: int
    page: int
    page_size: int


class CustomerSummaryResponse(BaseModel):
    customer_id: uuid.UUID
    customer_code: str
    name: str
    segment: str | None = None
    complaint_count: int
    open_complaint_count: int
    overdue_count: int
    open_fatal_count: int
    rma_count: int
    independent_rma_qty: int
    impact_qty: int
    ppm: float | None
    ppm_unavailable_reason: str | None = None
    ppm_target: float | None
    risk_light: str


class ComplaintCreate(BaseModel):
    complaint_no: str
    product_line_code: str
    customer_id: uuid.UUID
    product_id: str | None = None
    batch_no: str | None = None
    serial_number: str | None = None
    category: str
    severity: str
    defect_desc: str
    impact_qty: int = 0
    occurred_date: date | None = None
    received_date: date
    received_at: AwareDatetime | None = None
    customer_site: Reference | None = None
    customer_case_no: Reference | None = None
    product_revision: Reference | None = None
    prior_complaint_id: uuid.UUID | None = None
    source: ComplaintSourceRequest | None = None
    due_date: date | None = None
    status: str = "open"
    fmea_ref_id: uuid.UUID | None = None
    capa_ref_id: uuid.UUID | None = None
    has_rma: bool = False
    preliminary_response: str | None = None
    root_cause: str | None = None
    corrective_action: str | None = None
    attachments: list | None = None
    assignee_id: uuid.UUID | None = None
    supplier_responsibility: bool = False
    scar_ref_id: uuid.UUID | None = None
    supplier_id: uuid.UUID | None = None

    @field_validator("category")
    @classmethod
    def validate_category(cls, value: str) -> str:
        if value not in VALID_CATEGORIES:
            raise ValueError("invalid category")
        return value

    @field_validator("severity")
    @classmethod
    def validate_severity(cls, value: str) -> str:
        if value not in VALID_SEVERITIES:
            raise ValueError("invalid severity")
        return value

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str) -> str:
        if value not in VALID_COMPLAINT_STATUSES:
            raise ValueError("invalid status")
        return value


class ComplaintUpdate(BaseModel):
    complaint_no: str | None = None
    product_line_code: str | None = None
    customer_id: uuid.UUID | None = None
    product_id: str | None = None
    batch_no: str | None = None
    serial_number: str | None = None
    category: str | None = None
    severity: str | None = None
    defect_desc: str | None = None
    impact_qty: int | None = None
    confirmed_serial_numbers: list[Reference] | None = Field(default=None, max_length=2000)
    confirmation_evidence_ref: Reference | None = None
    confirmed_shipment_ids: dict[Reference, uuid.UUID] | None = Field(default=None, max_length=2000)
    confirmation_origin: Literal["incoming", "field"] | None = None
    change_reason: Explanation | None = None
    occurred_date: date | None = None
    received_date: date | None = None
    due_date: date | None = None
    status: str | None = None
    fmea_ref_id: uuid.UUID | None = None
    capa_ref_id: uuid.UUID | None = None
    has_rma: bool | None = None
    preliminary_response: str | None = None
    root_cause: str | None = None
    corrective_action: str | None = None
    attachments: list | None = None
    assignee_id: uuid.UUID | None = None
    supplier_responsibility: bool | None = None
    scar_ref_id: uuid.UUID | None = None
    supplier_id: uuid.UUID | None = None

    @field_validator("category")
    @classmethod
    def validate_category(cls, value: str | None) -> str | None:
        if value is not None and value not in VALID_CATEGORIES:
            raise ValueError("invalid category")
        return value

    @field_validator("severity")
    @classmethod
    def validate_severity(cls, value: str | None) -> str | None:
        if value is not None and value not in VALID_SEVERITIES:
            raise ValueError("invalid severity")
        return value

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str | None) -> str | None:
        if value is not None and value not in VALID_COMPLAINT_STATUSES:
            raise ValueError("invalid status")
        return value


class ComplaintResponse(BaseModel):
    complaint_id: uuid.UUID
    complaint_no: str
    product_line_code: str
    customer_id: uuid.UUID
    product_id: str | None
    batch_no: str | None
    serial_number: str | None
    category: str
    severity: str
    defect_desc: str
    impact_qty: int
    occurred_date: date | None
    received_date: date
    due_date: date | None
    status: str
    fmea_ref_id: uuid.UUID | None
    capa_ref_id: uuid.UUID | None
    has_rma: bool
    preliminary_response: str | None
    root_cause: str | None
    corrective_action: str | None
    attachments: list | None
    assignee_id: uuid.UUID | None
    supplier_responsibility: bool
    scar_ref_id: uuid.UUID | None
    supplier_id: uuid.UUID | None = None
    scar_no: str | None = None
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    closed_at: datetime | None

    model_config = {"from_attributes": True}


class ComplaintDetailResponse(ComplaintResponse):
    received_at: datetime | None = None
    customer_site: str | None = None
    customer_case_no: str | None = None
    product_revision: str | None = None
    sources: list[ComplaintSource] = Field(default_factory=list)
    duplicate_review: ComplaintDuplicateReview | None = None
    reply_history: list[ComplaintReply] = Field(default_factory=list)
    closure_evidence: list[ComplaintEvidence] = Field(default_factory=list)
    closure_history: list[ComplaintClosure] = Field(default_factory=list)
    customer_confirmation_required: bool = False
    customer_confirmation_policy: str | None = None
    reported_quantity: int | None = None
    confirmed_quantity: int | None = None
    confirmed_serial_numbers: list[str] = Field(default_factory=list)
    confirmation_evidence_ref: str | None = None
    confirmed_shipment_ids: dict[str, uuid.UUID] = Field(default_factory=dict)
    confirmation_origin: Literal["incoming", "field"] | None = None
    affected_scope: dict = Field(default_factory=dict)
    fmea_reference: ApprovedFMEAReference | None = None
    prior_complaint_id: uuid.UUID | None = None
    previous_closures: list[ComplaintPreviousClosure] = Field(default_factory=list)
    reopenings: list[ComplaintReopening] = Field(default_factory=list)
    additional_reported_serial_numbers: list[str] = Field(default_factory=list)
    shipment_notices: list[ComplaintShipmentNotice] = Field(default_factory=list)
    reply_schedule: ComplaintReplySchedule | None = None


class ComplaintListResponse(BaseModel):
    items: list[ComplaintResponse]
    total: int
    page: int
    page_size: int


class SCARRelatedCreate(BaseModel):
    supplier_id: uuid.UUID | None = None
    description: str | None = None
    requested_action: str | None = None
    due_date: date | None = None


class RMARecordCreate(BaseModel):
    rma_no: str
    product_line_code: str
    customer_id: uuid.UUID
    complaint_id: uuid.UUID | None = None
    product_id: str | None = None
    batch_no: str | None = None
    serial_number: str | None = None
    return_qty: int
    requested_qty: int | None = Field(None, ge=1)
    product_revision: Reference | None = None
    customer_site: Reference | None = None
    authorization: RMAAuthorizationRequest | None = None
    defect_type: str
    responsibility: str | None = None
    analysis_result: str | None = None
    corrective_action: str | None = None
    status: str = "open"
    fmea_ref_id: uuid.UUID | None = None
    capa_ref_id: uuid.UUID | None = None
    scar_ref_id: uuid.UUID | None = None
    attachments: list | None = None
    assignee_id: uuid.UUID | None = None
    tracking_number: str | None = None
    received_date: date | None = None

    @field_validator("responsibility")
    @classmethod
    def validate_responsibility(cls, value: str | None) -> str | None:
        if value is not None and value not in VALID_RESPONSIBILITIES:
            raise ValueError("invalid responsibility")
        return value

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str) -> str:
        if value not in VALID_RMA_STATUSES:
            raise ValueError("invalid status")
        return value


class RMARecordUpdate(BaseModel):
    rma_no: str | None = None
    product_line_code: str | None = None
    customer_id: uuid.UUID | None = None
    complaint_id: uuid.UUID | None = None
    product_id: str | None = None
    batch_no: str | None = None
    serial_number: str | None = None
    return_qty: int | None = None
    defect_type: str | None = None
    responsibility: str | None = None
    analysis_result: str | None = None
    corrective_action: str | None = None
    status: str | None = None
    fmea_ref_id: uuid.UUID | None = None
    capa_ref_id: uuid.UUID | None = None
    scar_ref_id: uuid.UUID | None = None
    attachments: list | None = None
    assignee_id: uuid.UUID | None = None
    tracking_number: str | None = None
    received_date: date | None = None
    closed_at: datetime | None = None

    @field_validator("responsibility")
    @classmethod
    def validate_responsibility(cls, value: str | None) -> str | None:
        if value is not None and value not in VALID_RESPONSIBILITIES:
            raise ValueError("invalid responsibility")
        return value

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str | None) -> str | None:
        if value is not None and value not in VALID_RMA_STATUSES:
            raise ValueError("invalid status")
        return value


class RMAClosureRequest(BaseModel):
    received_qty: int = Field(gt=0, strict=True)
    receipt_reference: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    disposed_qty: int = Field(gt=0, strict=True)
    disposition_reference: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    conclusion: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class RMACancellationRequest(BaseModel):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    customer_evidence_ref: Reference
    logistics_evidence_ref: Reference


class RMARecordResponse(BaseModel):
    rma_id: uuid.UUID
    rma_no: str
    product_line_code: str
    customer_id: uuid.UUID
    complaint_id: uuid.UUID | None
    product_id: str | None
    batch_no: str | None
    serial_number: str | None
    return_qty: int
    defect_type: str
    responsibility: str | None
    analysis_result: str | None
    corrective_action: str | None
    status: str
    fmea_ref_id: uuid.UUID | None
    capa_ref_id: uuid.UUID | None
    scar_ref_id: uuid.UUID | None
    attachments: list | None
    assignee_id: uuid.UUID | None
    tracking_number: str | None
    received_date: date | None
    closed_at: datetime | None
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class RMADetailResponse(RMARecordResponse):
    requested_qty: int
    product_revision: str | None = None
    customer_site: str | None = None
    fmea_reference: ApprovedFMEAReference | None = None
    authorization: RMAAuthorization | None = None
    authorization_state: str
    received_qty: int | None
    accepted_received_qty: int | None
    receipts: list[RMAReceipt] = Field(default_factory=list)
    units: list[RMAUnit] = Field(default_factory=list)
    inventory: RMAInventoryState
    quarantine_requests: list[RMAQuarantine] = Field(default_factory=list)
    lab_transfers: list[RMALabTransfer] = Field(default_factory=list)
    analysis_records: list[RMAAnalysis] = Field(default_factory=list)
    responsibility_decisions: list[RMAResponsibility] = Field(default_factory=list)
    disposition_approvals: list[RMADispositionApproval] = Field(default_factory=list)
    dispositions: list[RMADisposition] = Field(default_factory=list)
    disposed_qty: int
    compensations: list[RMACompensation] = Field(default_factory=list)
    compensated_qty: int
    closure: RMAFormalClosure | None = None


class RMARecordListResponse(BaseModel):
    items: list[RMARecordResponse]
    total: int
    page: int
    page_size: int


class SPCCPKInfo(BaseModel):
    product_line_code: str
    cpk: float | None = None
    ppk: float | None = None
    last_updated: datetime | None = None


class AuditSummary(BaseModel):
    completed_count: int = 0
    finding_count: int = 0
    last_audit_date: date | None = None


class CustomerQualityDashboardResponse(BaseModel):
    kpi: dict
    customers: list[CustomerSummaryResponse]
    trend: list[dict]
    complaints_by_status: dict[str, int]
    complaints_by_severity: dict[str, int]
    rma_by_status: dict[str, int]
    rma_by_responsibility: dict[str, int]
    # Enhanced fields
    spc_cpks: list[SPCCPKInfo] = []
    warranty_total: float = 0.0
    avg_satisfaction: float | None = None
    audit_summary: AuditSummary | None = None


class CustomerQualityTrendPoint(BaseModel):
    period: str
    complaints: int
    rma: int
    rma_qty: int


# ─── Shipment Record Schemas ───

class ShipmentRecordCreate(BaseModel):
    shipment_date: date
    quantity: int = Field(gt=0)
    product_line_code: str | None = None
    batch_no: str | None = None
    destination: str | None = None
    notes: str | None = None


class ShipmentRecordUpdate(BaseModel):
    shipment_date: date | None = None
    quantity: int | None = Field(default=None, gt=0)
    product_line_code: str | None = None
    batch_no: str | None = None
    destination: str | None = None
    notes: str | None = None


class ShipmentRecordResponse(BaseModel):
    shipment_id: uuid.UUID
    customer_id: uuid.UUID
    product_line_code: str | None
    shipment_date: date
    quantity: int
    batch_no: str | None
    destination: str | None
    notes: str | None
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ShipmentRecordListResponse(BaseModel):
    items: list[ShipmentRecordResponse]
    total: int
    page: int
    page_size: int
