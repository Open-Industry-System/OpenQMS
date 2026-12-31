import re
import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import AliasChoices, AliasPath, BaseModel, ConfigDict, Field, field_validator, model_validator


class AuditProgramCreate(BaseModel):
    program_year: int
    audit_type: str
    scope: str
    criteria: str
    product_line_code: str | None = None
    factory_id: uuid.UUID | None = None
    owner_id: uuid.UUID | None = None
    process_codes: list[str] = Field(default_factory=list)
    priority: str | None = None
    frequency_basis: str | None = None
    organizational_responsibilities: list[str] = Field(default_factory=list)

    @field_validator("audit_type")
    @classmethod
    def validate_audit_type(cls, v: str) -> str:
        if v not in ("system", "process", "product", "customer"):
            raise ValueError('audit_type must be one of "system", "process", "product", "customer"')
        return v


class AuditProgramUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    program_year: int | None = None
    audit_type: str | None = None
    scope: str | None = None
    criteria: str | None = None
    product_line_code: str | None = None

    @field_validator("audit_type")
    @classmethod
    def validate_audit_type(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if v not in ("system", "process", "product", "customer"):
            raise ValueError('audit_type must be one of "system", "process", "product", "customer"')
        return v


class AuditProgramResponse(BaseModel):
    program_id: uuid.UUID
    program_no: str
    program_year: int
    audit_type: str
    scope: str
    criteria: str
    status: str
    product_line_code: str | None = None
    factory_id: uuid.UUID | None = None
    owner_id: uuid.UUID | None = Field(None, validation_alias=AliasPath("internal_audit_data", "owner_id"))
    process_codes: list[str] = Field(default_factory=list, validation_alias=AliasPath("internal_audit_data", "process_codes"))
    priority: str | None = Field(None, validation_alias=AliasPath("internal_audit_data", "priority"))
    frequency_basis: str | None = Field(None, validation_alias=AliasPath("internal_audit_data", "frequency_basis"))
    organizational_responsibilities: list[str] = Field(
        default_factory=list, validation_alias=AliasPath("internal_audit_data", "organizational_responsibilities"),
    )
    applicable_assessments: list[str] = Field(
        default_factory=list, validation_alias=AliasPath("internal_audit_data", "applicable_assessments"),
    )
    created_by: uuid.UUID
    created_at: datetime

    model_config = {"from_attributes": True}


class AuditProgramListResponse(BaseModel):
    items: list[AuditProgramResponse]
    total: int
    page: int
    page_size: int


class AuditPlanCreate(BaseModel):
    audit_category: str = "internal"
    program_id: uuid.UUID | None = None
    audit_scope: str
    audit_criteria: str
    planned_date: date
    lead_auditor: uuid.UUID | None = None
    team_members: list | None = None
    checklist: list | None = None
    product_line_code: str | None = None
    customer_name: str | None = None
    customer_type: str | None = None
    audit_mode: str | None = None
    customer_id: uuid.UUID | None = None
    factory_id: uuid.UUID | None = None
    customer_site: str | None = None
    product_id: str | None = None
    product_revision: str | None = None
    process_code: str | None = None
    external_report_no: str | None = Field(default=None, max_length=100)
    customer_auditors: list[dict] = Field(default_factory=list)
    source: dict | None = None

    @model_validator(mode="after")
    def check_program_id_for_internal(self):
        if self.audit_category != "customer" and self.program_id is None:
            raise ValueError("program_id is required for internal audits")
        return self

    @field_validator("audit_category")
    @classmethod
    def validate_audit_category(cls, v: str) -> str:
        if v not in ("internal", "customer", "supplier"):
            raise ValueError('audit_category must be one of "internal", "customer", "supplier"')
        return v

    @field_validator("audit_mode")
    @classmethod
    def validate_audit_mode(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if v not in ("on_site", "remote"):
            raise ValueError('audit_mode must be one of "on_site", "remote"')
        return v

    @field_validator("customer_type")
    @classmethod
    def validate_customer_type(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if v not in ("OEM", "Tier 1", "Tier 2", "other"):
            raise ValueError('customer_type must be one of "OEM", "Tier 1", "Tier 2", "other"')
        return v


class AuditPlanUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    audit_scope: str | None = None
    audit_criteria: str | None = None
    planned_date: date | None = None
    actual_date: date | None = None
    lead_auditor: uuid.UUID | None = None
    team_members: list | None = None
    checklist: list | None = None
    product_line_code: str | None = None
    customer_name: str | None = None
    customer_type: str | None = None
    audit_mode: str | None = None


class AuditPlanResponse(BaseModel):
    audit_id: uuid.UUID
    plan_no: str
    program_id: uuid.UUID
    audit_scope: str
    audit_criteria: str
    planned_date: date
    actual_date: date | None
    lead_auditor: uuid.UUID | None
    team_members: list
    checklist: list
    status: str
    product_line_code: str | None = None
    audit_category: str = "internal"
    customer_name: str | None = None
    customer_type: str | None = None
    audit_mode: str | None = None
    customer_confirmation_doc: list = []
    created_by: uuid.UUID | None
    created_at: datetime
    factory_id: uuid.UUID | None = None
    customer_id: uuid.UUID | None = None
    external_report_no: str | None = Field(default=None, validation_alias="customer_report_no")
    customer_site: str | None = Field(None, validation_alias=AliasPath("customer_audit_data", "customer_site"))
    product_id: str | None = Field(None, validation_alias=AliasPath("customer_audit_data", "product_id"))
    product_revision: str | None = Field(None, validation_alias=AliasPath("customer_audit_data", "product_revision"))
    process_code: str | None = Field(None, validation_alias=AliasPath("customer_audit_data", "process_code"))
    customer_auditors: list[dict] = Field(default_factory=list, validation_alias=AliasPath("customer_audit_data", "customer_auditors"))
    sources: list[dict] = Field(default_factory=list, validation_alias=AliasPath("customer_audit_data", "sources"))
    report_status: str | None = Field(None, validation_alias=AliasPath("customer_audit_data", "report_status"))
    customer_conclusion: str | None = Field(None, validation_alias=AliasPath("customer_audit_data", "customer_conclusion"))
    cancellation: dict | None = Field(None, validation_alias=AliasPath("customer_audit_data", "cancellation"))
    closure_record: dict | None = Field(None, validation_alias=AliasPath("customer_audit_data", "closure_record"))
    closure: dict | None = Field(None, validation_alias=AliasPath("customer_audit_data", "closure"))
    parent_audit_id: uuid.UUID | None = Field(None, validation_alias=AliasChoices(
        AliasPath("customer_audit_data", "parent_audit_id"), AliasPath("internal_audit_data", "parent_audit_id"),
    ))
    closed_report_version: int | None = Field(None, validation_alias=AliasPath("internal_audit_data", "closed_report_version"))
    closed_by: uuid.UUID | None = Field(None, validation_alias=AliasPath("internal_audit_data", "closed_by"))
    closed_at: datetime | None = Field(None, validation_alias=AliasPath("internal_audit_data", "closed_at"))
    schedule_history: list[dict] = Field(default_factory=list, validation_alias=AliasPath("customer_audit_data", "schedule_history"))
    schedule_notifications: list[dict] = Field(
        default_factory=list, validation_alias=AliasPath("customer_audit_data", "schedule_notifications")
    )

    model_config = {"from_attributes": True}

    @model_validator(mode="after")
    def default_customer_report_status(self):
        if self.audit_category == "customer" and self.report_status is None:
            self.report_status = "awaiting_customer_report"
        return self


class AuditPlanListResponse(BaseModel):
    items: list[AuditPlanResponse]
    total: int
    page: int
    page_size: int


class AuditFindingCreate(BaseModel):
    audit_id: uuid.UUID
    clause_ref: str | None = None
    finding_type: str
    description: str
    root_cause: str | None = None
    correction: str | None = None
    corrective_action: str | None = None
    due_date: date | None = None
    customer_finding_no: str | None = Field(default=None, max_length=100)
    finding_no: str | None = Field(default=None, max_length=100)
    process_code: str | None = None
    shift: str | None = None
    lot_no: str | None = None
    criteria_version: int | None = Field(default=None, gt=0)
    assignee_id: uuid.UUID | None = None
    evidence: list[dict] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    action_requirement: dict | None = None

    @field_validator("finding_type")
    @classmethod
    def validate_finding_type(cls, v: str) -> str:
        if v not in ("major_nc", "minor_nc", "ofi", "observation"):
            raise ValueError('finding_type must be one of "major_nc", "minor_nc", "ofi", "observation"')
        return v


class AuditFindingUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    clause_ref: str | None = None
    finding_type: str | None = None
    change_reason: str | None = None
    description: str | None = None
    root_cause: str | None = None
    correction: str | None = None
    corrective_action: str | None = None
    due_date: date | None = None
    remediation: dict | None = None
    disposition: dict | None = None
    capa_ref_id: uuid.UUID | None = None

    @field_validator("finding_type")
    @classmethod
    def validate_finding_type(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if v not in ("major_nc", "minor_nc", "ofi", "observation"):
            raise ValueError('finding_type must be one of "major_nc", "minor_nc", "ofi", "observation"')
        return v


class AuditFindingResponse(BaseModel):
    finding_id: uuid.UUID
    audit_id: uuid.UUID
    clause_ref: str | None
    finding_type: str
    description: str
    root_cause: str | None
    correction: str | None
    corrective_action: str | None
    capa_ref_id: uuid.UUID | None
    status: str
    due_date: date | None
    closed_at: datetime | None
    customer_confirmed: bool = False
    customer_confirmation_date: date | None = None
    customer_confirmation_attachments: list = []
    created_by: uuid.UUID | None
    created_at: datetime
    customer_finding_no: str | None = None
    finding_no: str | None = Field(None, validation_alias=AliasPath("internal_audit_data", "finding_no"))
    process_code: str | None = Field(None, validation_alias=AliasChoices(
        AliasPath("customer_audit_data", "process_code"), AliasPath("internal_audit_data", "process_code"),
    ))
    shift: str | None = Field(None, validation_alias=AliasPath("internal_audit_data", "shift"))
    lot_no: str | None = Field(None, validation_alias=AliasPath("internal_audit_data", "lot_no"))
    follow_up: dict | None = Field(None, validation_alias=AliasPath("internal_audit_data", "follow_up"))
    criteria_version: int | None = Field(None, validation_alias=AliasPath("customer_audit_data", "criteria_version"))
    assignee_id: uuid.UUID | None = Field(None, validation_alias=AliasChoices(
        AliasPath("customer_audit_data", "assignee_id"), AliasPath("internal_audit_data", "assignee_id"),
    ))
    evidence: list[dict] = Field(default_factory=list, validation_alias=AliasChoices(
        AliasPath("customer_audit_data", "evidence"), AliasPath("internal_audit_data", "evidence"),
    ))
    action_requirement: dict | None = Field(None, validation_alias=AliasPath("customer_audit_data", "action_requirement"))
    missing_requirements: list[str] = Field(default_factory=list, validation_alias=AliasPath("customer_audit_data", "missing_requirements"))
    remediation: dict | None = Field(None, validation_alias=AliasPath("customer_audit_data", "remediation"))
    disposition: dict | None = Field(None, validation_alias=AliasPath("customer_audit_data", "disposition"))
    effectiveness_status: str | None = Field(None, validation_alias=AliasPath("customer_audit_data", "effectiveness_status"))
    pending_action: dict | None = Field(None, validation_alias=AliasPath("customer_audit_data", "pending_action"))
    confirmation_history: list[dict] = Field(
        default_factory=list, validation_alias=AliasPath("customer_audit_data", "confirmation_history")
    )
    current_submitted_version: int | None = Field(
        None, validation_alias=AliasPath("customer_audit_data", "current_submitted_version")
    )

    model_config = {"from_attributes": True}

    @model_validator(mode="after")
    def read_legacy_criteria_version(self):
        if self.criteria_version is None and self.clause_ref:
            version = re.search(r"(?<![A-Za-z0-9])v(\d+)(?!\d)", self.clause_ref, re.IGNORECASE)
            if version:
                self.criteria_version = int(version.group(1))
        return self


class AuditFindingListResponse(BaseModel):
    items: list[AuditFindingResponse]
    total: int
    page: int
    page_size: int


class AuditorInfoUpdate(BaseModel):
    is_auditor: bool
    qualifications: list[str]
    last_qualification_date: str | None = None
    qualification_basis: str | None = None
    minimum_annual_audits: int | None = Field(None, ge=1)


class AuditChecklistTemplateCreate(BaseModel):
    audit_type: str
    name: str
    items: list[dict] = []


class AuditChecklistTemplateResponse(BaseModel):
    template_id: uuid.UUID
    name: str
    audit_type: str
    items: list[dict]
    is_default: bool
    created_by: uuid.UUID | None
    created_at: datetime

    model_config = {"from_attributes": True}


class AuditStatsResponse(BaseModel):
    program_count: int
    planned_count: int
    in_progress_count: int
    completed_count: int
    open_findings: int
    major_nc_count: int
    required_findings: int = 0
    closed_required_findings: int = 0
    open_required_finding_ids: list[uuid.UUID] = Field(default_factory=list)
    closure_rate: float = 0


class FindingClosureRequest(BaseModel):
    effectiveness_evidence: str | None = Field(default=None, max_length=2000)


class FindingTransitionRequest(FindingClosureRequest):
    action: str
    customer_confirmed: bool | None = None
    customer_confirmation_date: date | None = None
    customer_confirmation_attachments: list | None = None

    @field_validator("action")
    @classmethod
    def validate_action(cls, v: str) -> str:
        if v not in ("start_progress", "close"):
            raise ValueError('action must be one of "start_progress", "close"')
        return v


class CustomerAuditAttachment(BaseModel):
    file_name: str
    file_url: str
    file_size: int | None = None
    file_type: str | None = None
    uploaded_at: str | None = None
    uploaded_by: str | None = None


class CustomerAuditStatsResponse(BaseModel):
    total_customer_audits: int
    planned: int
    in_progress: int
    completed: int
    open_findings: int
    major_nc_count: int
    customer_confirmed_count: int
    pending_confirmation_count: int
    closed_findings_count: int = 0
    overdue_count: int = 0
    observation_count: int = 0


class CustomerConfirmationRequest(BaseModel):
    confirmation_date: date
    attachments: list[CustomerAuditAttachment] = []
    customer_id: uuid.UUID | None = None
    finding_id: uuid.UUID | None = None
    confirmer_name: str | None = None
    evidence_version: int | None = Field(default=None, gt=0)
    decision: Literal[
        "corrective_action_accepted", "plan_accepted", "supplement_required",
        "report_received", "final_report_accepted", "findings_accepted",
    ] | None = None
    missing_evidence: list[str] = Field(default_factory=list)
    report_version: int | None = Field(default=None, gt=0)
    findings: list[dict] = Field(default_factory=list)
    scope: str | None = None
    zero_findings: bool = False


class CustomerAuditReportRequest(BaseModel):
    external_report_no: str = Field(min_length=1, max_length=100)
    version: int = Field(gt=0)
    issued_on: date
    criteria_version: int = Field(gt=0)
    actual_scope: str = Field(min_length=1)
    customer_conclusion: Literal["findings_issued", "limited_scope", "no_findings"]
    checked_items: list[str] = Field(min_length=1)
    not_covered: list[dict] = Field(default_factory=list)
    assessment: dict | None = None
    attachment: dict
    correction_reason: str | None = None


class CustomerVerificationCriteria(BaseModel):
    minimum_changeovers: int = Field(gt=0)
    process_step: str = Field(min_length=1)
    spec_revision: str = Field(min_length=1)
    lower_limit_mm: float = Field(allow_inf_nan=False)
    upper_limit_mm: float = Field(allow_inf_nan=False)
    correction_effective_date: date


class CustomerVerificationRecord(BaseModel):
    changeover_id: str = Field(min_length=1)
    process_step: str
    date: date
    spec_revision: str
    outer_diameter_mm: float = Field(allow_inf_nan=False)
    record_reference: str = Field(min_length=1)


class CustomerVerificationRequest(BaseModel):
    criteria: CustomerVerificationCriteria
    verifier_id: uuid.UUID | None = None
    records: list[CustomerVerificationRecord]


class CustomerAuditSubmissionRequest(BaseModel):
    version: int = Field(gt=0)
    customer_id: uuid.UUID
    recipient: str = Field(min_length=1)
    requested_at: datetime
    evidence_references: list[str] = Field(min_length=1)
    delivery_status: Literal["draft", "failed", "delivered"]
    delivery_reference: str | None = None


class CustomerAuditCorrectionRequest(BaseModel):
    finding_type: Literal["major_nc", "minor_nc", "observation", "ofi"]
    reason: str = Field(min_length=1)
    customer_source_ref: str = Field(min_length=1)


class CustomerAuditRevisionRequest(BaseModel):
    criteria_version: int = Field(gt=0)
    audit_criteria: str = Field(min_length=1)
    checklist: list[dict]
    source: dict
    audit_scope: str = Field(min_length=1)
    customer_specific_requirements: list[str] = Field(default_factory=list)


class CustomerReauditRequest(BaseModel):
    reason: str = Field(min_length=1)
    source_ref: str = Field(min_length=1)
    affected_finding_id: uuid.UUID | None = None


class CustomerAuditCancellationRequest(BaseModel):
    reason: str = Field(min_length=1)
    source_ref: str = Field(min_length=1)


class CustomerAuditLinkRequest(BaseModel):
    kind: Literal["capa", "control_plan"]
    record_id: uuid.UUID
    revision: int | None = Field(default=None, gt=0)
    process_step: str | None = None
    control_item_id: uuid.UUID | None = None
    effective_date: date | None = None
    shopfloor_evidence: dict | None = None


class CustomerAuditScheduleRequest(BaseModel):
    planned_date: date
    department: str = Field(min_length=1)
    assignee_id: uuid.UUID
    required_documents: list[str] = Field(min_length=1)
    source: dict
    reason: str | None = None


class CustomerAuditFollowupRequest(BaseModel):
    assignee_id: uuid.UUID
    due_date: date
    action: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    request_ref: str = Field(min_length=1)
