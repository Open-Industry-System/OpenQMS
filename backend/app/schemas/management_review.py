from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import AliasPath, AwareDatetime, BaseModel, Field, field_validator


class ReviewOutputCreate(BaseModel):
    category: str
    description: str
    responsible_id: uuid.UUID | None = None
    due_date: date | None = None
    source_ids: list[str] = Field(default_factory=list)
    priority: str | None = None
    verification_method: str | None = None

    @field_validator("category")
    @classmethod
    def validate_category(cls, v: str) -> str:
        if v not in ("improvement_opportunity", "system_change", "resource_need"):
            raise ValueError("invalid category")
        return v


class ReviewOutputUpdate(BaseModel):
    category: str | None = None
    description: str | None = None
    responsible_id: uuid.UUID | None = None
    due_date: date | None = None
    status: str | None = None
    completion_notes: str | None = None
    implementation_evidence: list[str] | None = None
    reason: str | None = None

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: str | None) -> str | None:
        if v and v not in ("pending", "in_progress", "completed", "verified"):
            raise ValueError("invalid status")
        return v


class ReviewOutputVerify(BaseModel):
    verification_notes: str
    outcome: Literal["passed", "failed"] = "passed"
    evidence: list[dict] = Field(default_factory=list)


class ReviewOutputResponse(BaseModel):
    output_id: uuid.UUID
    review_id: uuid.UUID
    category: str
    description: str
    responsible_id: uuid.UUID | None
    due_date: date | None
    status: str
    completion_notes: str | None
    verified_by: uuid.UUID | None
    verified_at: date | None
    verification_notes: str | None
    created_at: datetime
    updated_at: datetime
    source_ids: list[str] = Field(default_factory=list, validation_alias=AliasPath("workflow_data", "source_ids"))
    priority: str | None = Field(None, validation_alias=AliasPath("workflow_data", "priority"))
    verification_method: str | None = Field(None, validation_alias=AliasPath("workflow_data", "verification_method"))
    implementation_evidence: list[str] = Field(
        default_factory=list, validation_alias=AliasPath("workflow_data", "implementation_evidence"),
    )
    verification_history: list[dict] = Field(
        default_factory=list, validation_alias=AliasPath("workflow_data", "verification_history"),
    )

    model_config = {"from_attributes": True}


class ReportSection(BaseModel):
    key: str
    title: str
    source: Literal["data_package", "manual_input"]
    base_text: str
    ai_analysis: str
    findings: list[str]
    recommendations: list[str]
    manual_text: str
    data_snapshot: dict | str | list | int | float | bool | None

    model_config = {"extra": "ignore"}


class ReportContent(BaseModel):
    generated_at: str | None = None
    generation_model: str | None = None
    llm_enriched: bool = False
    sections: list[ReportSection] = []
    executive_summary: str | None = None
    overall_recommendations: list[str] = []
    updated_at: str | None = None
    snapshot_id: str | None = None
    draft_version: int | None = Field(None, gt=0)
    attendees: list[str] | None = None
    meeting_minutes: str | None = None
    conclusions: list[dict] | None = None
    decisions: list[dict] | None = None
    customer_action_plans: list[dict] | None = None

    model_config = {"extra": "ignore"}


class ManagementReviewCreate(BaseModel):
    title: str
    review_date: date
    product_line_code: str | None = None
    location: str | None = None
    chair_person_id: uuid.UUID
    participants: list[dict] | None = None
    factory_id: uuid.UUID | None = None
    period_start: date | None = None
    period_end: date | None = None
    as_of: AwareDatetime | None = None
    product_line_codes: list[str] | None = None


class ManagementReviewUpdate(BaseModel):
    title: str | None = None
    review_date: date | None = None
    actual_date: date | None = None
    product_line_code: str | None = None
    location: str | None = None
    chair_person_id: uuid.UUID | None = None
    participants: list[dict] | None = None
    meeting_minutes: str | None = None
    manual_inputs: dict | None = None
    attachments: list[dict] | None = None
    period_start: date | None = None
    period_end: date | None = None
    as_of: AwareDatetime | None = None
    product_line_codes: list[str] | None = None


class ManagementReviewResponse(BaseModel):
    review_id: uuid.UUID
    doc_no: str
    title: str
    review_date: date
    actual_date: date | None
    status: str
    report_status: str
    product_line_code: str | None
    location: str | None
    chair_person_id: uuid.UUID
    participants: list[dict] | None
    meeting_minutes: str | None
    data_package: dict | None
    manual_inputs: dict | None
    generated_report: ReportContent | None
    attachments: list[dict] | None
    created_by: uuid.UUID
    updated_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    factory_id: uuid.UUID | None = None
    period_start: date | None = Field(None, validation_alias=AliasPath("workflow_data", "period_start"))
    period_end: date | None = Field(None, validation_alias=AliasPath("workflow_data", "period_end"))
    as_of: datetime | None = Field(None, validation_alias=AliasPath("workflow_data", "as_of"))
    product_line_codes: list[str] | None = Field(None, validation_alias=AliasPath("workflow_data", "product_line_codes"))

    model_config = {"from_attributes": True}


class ManagementReviewListResponse(BaseModel):
    items: list[ManagementReviewResponse]
    total: int
    page: int
    page_size: int


class ReportGenerateRequest(BaseModel):
    use_llm: bool = True


class ReportGenerateResponse(BaseModel):
    report_status: Literal["none", "draft", "final"]
    generated_report: ReportContent


class ReportSaveDraftRequest(BaseModel):
    generated_report: ReportContent


class ReportVersionResponse(BaseModel):
    report_id: uuid.UUID
    review_id: uuid.UUID
    version_no: int
    content: ReportContent
    created_by: uuid.UUID
    finalized_by: uuid.UUID | None
    finalized_at: datetime | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ReportExportResponse(BaseModel):
    markdown: str


class CollectDataRequest(BaseModel):
    period_start: date | None = None
    period_end: date | None = None
    as_of: AwareDatetime | None = None
    reason: str | None = None


class StartReviewRequest(BaseModel):
    snapshot_id: str | None = None
    participants: list[dict] | None = None


class CloseReviewRequest(BaseModel):
    report_version: int | None = Field(None, gt=0)


class SignoffRequest(BaseModel):
    snapshot_id: str = Field(min_length=1)
    draft_version: int = Field(gt=0)


class ReopenReviewRequest(BaseModel):
    reason: str = Field(min_length=1)
    base_version: int | None = Field(None, gt=0)
    affected_scope: list[str] = Field(default_factory=list)


class ReviewRiskAssessmentRequest(BaseModel):
    risk_id: uuid.UUID
    source_type: Literal["audit_finding", "complaint", "process_change"]
    decision: Literal["schedule", "retain_schedule"]
    reason: str = Field(min_length=1)
    owner_id: uuid.UUID
    scheduled_for: date | None = None


class InputDispositionRequest(BaseModel):
    state: Literal["not_applicable", "pending"]
    reason: str | None = None


class InputConflictResolutionRequest(BaseModel):
    selected_source: Literal["system", "manual"]
    reason: str = Field(min_length=1)
