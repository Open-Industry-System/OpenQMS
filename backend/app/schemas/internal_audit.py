"""Requests for recording formal internal audit evidence."""

from datetime import date
from uuid import UUID

from pydantic import BaseModel, Field


class AuditScopeEntry(BaseModel):
    process_code: str = Field(min_length=1)
    shift: str = Field(min_length=1)


class UncoveredScopeEntry(AuditScopeEntry):
    reason: str = Field(min_length=1)
    follow_up_due_date: date


class InternalReportRequest(BaseModel):
    report_date: date
    criteria_version: str = Field(min_length=1)
    actual_scope: list[AuditScopeEntry] = Field(min_length=1)
    uncovered_scope: list[UncoveredScopeEntry]
    finding_ids: list[UUID]
    conclusion: str = Field(min_length=1)
    supersedes_version: int | None = Field(None, gt=0)
    change_reason: str | None = None


class PublishReportRequest(BaseModel):
    recipient_ids: list[UUID] = Field(min_length=1)


class CompleteAuditRequest(BaseModel):
    report_version: int | None = Field(None, gt=0)


class InternalRevisionRequest(BaseModel):
    reason: str = Field(min_length=1)
    audit_criteria: str = Field(min_length=1)
    checklist: list[dict] = Field(min_length=1)
    approved_basis_refs: list[str] = Field(min_length=1)


class InternalReauditRequest(BaseModel):
    reason: str = Field(min_length=1)
    source_ref: str = Field(min_length=1)
    related_finding_id: UUID | None = None
    previous_report_version: int = Field(gt=0)


class InternalScheduleChangeRequest(BaseModel):
    reason: str = Field(min_length=1)
    source_ref: str | None = None
    follow_up_date: date | None = None


class VerificationCriteria(BaseModel):
    minimum_changeovers: int = Field(gt=0)
    process_code: str = Field(min_length=1)
    shift: str = Field(min_length=1)
    spec_revision: str = Field(min_length=1)
    lower_limit_mm: float = Field(allow_inf_nan=False)
    upper_limit_mm: float = Field(allow_inf_nan=False)


class VerificationRequest(BaseModel):
    implementation: dict
    records: list[dict]
    criteria: VerificationCriteria
    release_block_check: dict


class FollowUpRequest(BaseModel):
    assignee_id: UUID | None = None
    due_date: date | None = None
    action_required: bool
    next_action: str | None = None
    assessment: str = Field(min_length=1)
    reason: str | None = None


class FollowUpReminderRequest(BaseModel):
    request_id: str = Field(min_length=1)


class CAPALinkRequest(BaseModel):
    capa_id: UUID


class ProgramRiskTrigger(BaseModel):
    kind: str = Field(min_length=1)
    reference: str = Field(min_length=1)


class ProgramRevisionRequest(BaseModel):
    trigger: ProgramRiskTrigger
    decision: str = Field(pattern=r"^(add_audit|retain_schedule)$")
    reason: str = Field(min_length=1)
    process_code: str = Field(min_length=1)
    additional_date: date | None = None


class ShiftRuleRequest(BaseModel):
    process_code: str = Field(min_length=1)
    customer_requirement_revision: str = Field(min_length=1)
    effective_on: date
    minimum_audits_per_shift: dict[str, int] = Field(min_length=1)
