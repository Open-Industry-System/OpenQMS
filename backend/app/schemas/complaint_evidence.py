from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, StringConstraints


Reference = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Explanation = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
Version = Annotated[int, Field(gt=0, le=2147483647, strict=True)]
DeliveryStatus = Literal["draft", "sent", "delivered", "returned_mail", "delivery_unknown"]
EvidenceKind = Literal["disposition", "corrective_evidence", "customer_confirmation"]
EvidenceStatus = Literal["completed", "verified", "not_required", "accepted", "rejected"]


class ComplaintSourceRequest(BaseModel):
    channel: Literal["email", "manual", "portal", "telephone"]
    reference: Reference


class ComplaintSource(ComplaintSourceRequest):
    recorded_by: UUID
    recorded_at: datetime


class ComplaintDuplicateReview(BaseModel):
    status: Literal["pending"] = "pending"
    candidate_ids: list[UUID] = Field(default_factory=list)


class ComplaintIntake(BaseModel):
    customer_site: str | None = None
    customer_case_no: str | None = None
    received_at: datetime | None = None
    product_revision: str | None = None
    prior_complaint_id: UUID | None = None
    site_key: str | None = None
    case_key: str | None = None
    sources: list[ComplaintSource] = Field(default_factory=list)
    duplicate_review: ComplaintDuplicateReview | None = None


class ComplaintDelivery(BaseModel):
    delivery_status: DeliveryStatus
    delivery_reference: Reference | None = None
    delivered_at: AwareDatetime | None = None


class ComplaintDeliveryRecord(ComplaintDelivery):
    recorded_by: UUID
    recorded_at: datetime


class ComplaintReplyRequest(ComplaintDelivery):
    stage: Literal["acknowledgement", "preliminary", "final"]
    version: Version | None = None
    text: Explanation
    report_reference: Reference | None = None
    channel: Literal["manual_record"] = "manual_record"
    recipient_customer_id: UUID


class ComplaintReplyReceipt(ComplaintDelivery):
    version: Version


class ComplaintReply(ComplaintReplyRequest):
    reply_id: UUID
    version: Version
    recorded_by: UUID
    recorded_at: datetime
    approval_by: UUID | None = None
    delivery_history: list[ComplaintDeliveryRecord]


class ComplaintEvidenceRequest(BaseModel):
    kind: EvidenceKind
    status: EvidenceStatus
    reference: Reference
    reason: Explanation
    reply_version: Version | None = None


class ComplaintEvidence(ComplaintEvidenceRequest):
    evidence_id: UUID
    recorded_by: UUID
    recorded_at: datetime


class ComplaintCloseDisposition(BaseModel):
    status: Literal["completed", "complete", "pending", "not_required"]
    references: list[Reference] = Field(default_factory=list)


class ComplaintCloseCorrection(BaseModel):
    status: Literal["verified", "pending", "not_required"]
    reference: Reference | None = None


class ComplaintCloseConfirmation(BaseModel):
    status: Literal["accepted", "rejected", "awaiting", "not_required"]
    reference: Reference | None = None
    reply_version: Version | None = None


class ComplaintCloseRequest(BaseModel):
    final_reply: ComplaintReplyReceipt
    disposition: ComplaintCloseDisposition
    corrective_evidence: ComplaintCloseCorrection
    customer_confirmation: ComplaintCloseConfirmation | None = None
    closure_basis: Explanation


class ComplaintClosure(ComplaintCloseRequest):
    closed_by: UUID
    closed_at: datetime


class ComplaintImpactConfirmation(BaseModel):
    serial_numbers: list[Reference] = Field(max_length=2000)
    evidence_reference: Reference
    shipments: dict[Reference, UUID] = Field(default_factory=dict, max_length=2000)
    origin: Literal["incoming", "field"] | None = None
    confirmed_by: UUID
    confirmed_at: datetime


class ApprovedFMEAReference(BaseModel):
    fmea_id: UUID
    document_no: str
    approved_version: int


class ComplaintCancellationRequest(BaseModel):
    reason: Explanation
    customer_evidence_ref: Reference


class ComplaintReopenRequest(ComplaintCancellationRequest):
    new_serial_numbers: list[Reference] = Field(min_length=1, max_length=2000)


class ComplaintReopening(ComplaintReopenRequest):
    reopened_by: UUID
    reopened_at: datetime
    previous_closed_at: datetime
    previous_final_version: int


class ComplaintPreviousClosure(BaseModel):
    closed_at: datetime
    approval: ComplaintClosure | None = None


class ComplaintShipmentEvidence(BaseModel):
    status: Literal["confirmed"]
    shipment_id: UUID
    confirmed_serial_numbers: list[Reference] = Field(min_length=1, max_length=2000)


class ComplaintShipmentNoticeRequest(BaseModel):
    channel: Literal["manual_record"]
    recipient_customer_id: UUID
    recipient_site: Reference
    recipient_address: Reference
    notice_version: Version
    notice_text: Explanation
    notified_at: AwareDatetime
    affected_quantity: Version
    delivery_reference: Reference
    shipment_evidence: ComplaintShipmentEvidence
    delivery_status: Literal["delivered", "returned_mail", "delivery_unknown"]
    recipient_confirmed_at: AwareDatetime | None = None


class ComplaintShipmentNotice(ComplaintShipmentNoticeRequest):
    notice_id: UUID
    shipment_id: UUID
    containment_task_id: UUID
    requires_follow_up: bool
    recorded_by: UUID
    recorded_at: datetime


ComplaintReplyStage = Literal["acknowledge", "preliminary", "final"]


class ComplaintReplyDeadlines(BaseModel):
    acknowledge: AwareDatetime
    preliminary: AwareDatetime
    final: AwareDatetime


class ComplaintScheduleRequest(BaseModel):
    factory_timezone: Reference
    checked_at: AwareDatetime
    deadlines: ComplaintReplyDeadlines
    completed_stages: list[ComplaintReplyStage] = Field(default_factory=list, max_length=3)


class ComplaintReplySchedule(ComplaintScheduleRequest):
    recorded_by: UUID
    recorded_at: datetime


class ComplaintWorkflow(BaseModel):
    intake: ComplaintIntake = Field(default_factory=ComplaintIntake)
    original_defect: str | None = None
    reported_quantity: int | None = None
    impact_confirmation: ComplaintImpactConfirmation | None = None
    fmea_reference: ApprovedFMEAReference | None = None
    reopenings: list[ComplaintReopening] = Field(default_factory=list)
    shipment_notices: list[ComplaintShipmentNotice] = Field(default_factory=list)
    reply_schedule: ComplaintReplySchedule | None = None
    reply_history: list[ComplaintReply] = Field(default_factory=list)
    closure_evidence: list[ComplaintEvidence] = Field(default_factory=list)
    closure_history: list[ComplaintClosure] = Field(default_factory=list)
    reply_keys: dict[str, UUID] = Field(default_factory=dict)
