import uuid
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, Field, StringConstraints, ValidationInfo, field_validator

Reference = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
ReplyVersion = Annotated[int, Field(ge=1)]
SCARStage = Literal["containment", "corrective_plan", "effectiveness"]
SCARStockPosition = Literal["supplier_stock", "in_transit", "receiving_stock", "already_used"]
SCARContainmentOutcome = Literal["stopped", "held", "sorted", "conforming", "returned", "scrapped", "reworked"]
StockQuantity = Annotated[int, Field(strict=True, ge=0)]


class SCARDraftFacts(BaseModel):
    manufacturing_site: Reference | None = None
    part_no: Reference | None = None
    part_revision: Reference | None = None
    process_scope: Reference | None = None
    lot_numbers: list[Reference] = Field(default_factory=list, max_length=50)
    evidence_refs: list[Reference] = Field(default_factory=list, max_length=50)


class SCARRecipient(BaseModel):
    supplier_id: uuid.UUID
    email: Reference
    active: bool = True


class SCARDeadlines(BaseModel):
    containment: AwareDatetime
    corrective_plan: AwareDatetime
    effectiveness: AwareDatetime


class SCARIssuedVersion(BaseModel):
    version: ReplyVersion
    scar_no: str
    description: str
    requested_action: str
    scope: SCARDraftFacts
    factory_id: uuid.UUID
    product_line_code: str
    source_type: str
    source_id: uuid.UUID | None
    recipient: SCARRecipient
    recipient_name: str
    deadlines: SCARDeadlines
    owner_id: uuid.UUID
    owner_name: str
    issued_by: uuid.UUID
    issued_at: AwareDatetime
    approved_at: AwareDatetime


SCARDeliveryState = Literal["sent", "failed", "unknown", "received", "manual_handover"]


class SCARDeliveryRequest(BaseModel):
    version: ReplyVersion
    state: SCARDeliveryState
    reference: Reference
    recipient: Reference
    occurred_at: AwareDatetime | None = None


class SCARDelivery(BaseModel):
    version: ReplyVersion
    channel: Literal["manual", "mail_record"]
    state: SCARDeliveryState = "manual_handover"
    reference: Reference
    recorded_at: AwareDatetime
    recorded_by: uuid.UUID
    recipient: str | None = None
    occurred_at: AwareDatetime | None = None
    received_at: AwareDatetime | None = None
    retry_allowed: bool = False


class SCARContentRevision(BaseModel):
    version: ReplyVersion
    description: str
    requested_action: str | None = None
    revision_reason: Reference | None = None
    approved_by: uuid.UUID | None = None
    approved_at: AwareDatetime | None = None
    original_issued_on: date | None = None
    origin: Literal["legacy_snapshot", "approved_correction"]


class SCARDeadlineChange(BaseModel):
    stage: SCARStage
    old_due_at: AwareDatetime
    new_due_at: AwareDatetime
    reason: Reference


class SCARApprovedDeadlineChange(SCARDeadlineChange):
    approved_by: uuid.UUID
    approved_at: AwareDatetime


class SCARStageReceipt(BaseModel):
    stage: SCARStage
    reply_version: ReplyVersion
    received_at: AwareDatetime
    has_evidence: bool
    source_message_id: str | None = None
    supplier_responder: str | None = None
    channel: str | None = None
    evidence_refs: list[str] = Field(default_factory=list)
    recorded_by: uuid.UUID | None = None
    content: str | None = None


class SCARMilestone(BaseModel):
    name: SCARStage
    due_at: AwareDatetime
    received_at: AwareDatetime | None = None
    submission_status: Literal["awaiting", "on_time", "late"]
    overdue: bool = False
    evidence_pending: bool = False
    source_message_id: str | None = None
    reply_version: ReplyVersion | None = None


class SCARAffectedPositions(BaseModel):
    supplier_stock: StockQuantity | None = None
    in_transit: StockQuantity | None = None
    receiving_stock: StockQuantity | None = None
    already_used: StockQuantity | None = None


class SCARContainmentDisposition(BaseModel):
    position: SCARStockPosition = "receiving_stock"
    result: SCARContainmentOutcome
    quantity: Annotated[int, Field(strict=True, gt=0)]
    reference: Reference | None = None


class SCARContainmentSubmission(BaseModel):
    source_inspection_id: uuid.UUID
    lot_no: Reference
    affected_positions: SCARAffectedPositions
    dispositions: list[SCARContainmentDisposition] = Field(default_factory=list, max_length=50)
    executed_at: AwareDatetime | None = None
    responsible_person: Reference | None = None
    evidence_refs: list[Reference] = Field(default_factory=list, max_length=50)


class SCARIqcDispositionProof(BaseModel):
    disposition_id: uuid.UUID
    receipt_id: uuid.UUID
    receipt_reference: str
    reference: str
    type: Literal["return", "scrap", "sort", "rework"]
    quantity: StockQuantity
    confirmed_at: AwareDatetime
    confirmed_by: uuid.UUID


class SCARContainmentRecord(SCARContainmentSubmission):
    version: ReplyVersion
    reply_version: ReplyVersion
    source_inspection_no: str
    source_received_quantity: StockQuantity | None
    recorded_at: AwareDatetime
    recorded_by: uuid.UUID
    recorded_by_name: str | None = None
    confirmed_iqc_dispositions: list[SCARIqcDispositionProof] = Field(default_factory=list)
    pending_checks: list[str] = Field(default_factory=list)
    complete: bool


class SCARConfirmedCause(BaseModel):
    cause_id: Reference
    kind: Literal["occurrence", "escape"]
    statement: Reference
    evidence_refs: list[Reference] = Field(min_length=1, max_length=20)


class SCARImplementedAction(BaseModel):
    cause_id: Reference
    description: Reference
    owner_id: uuid.UUID
    completed_on: date
    manufacturing_site: Reference
    evidence_reference: Reference
    document_decision: Literal["approved_update", "no_update_required"]
    document_reference: Reference
    document_revision: Reference | None = None
    document_approval_reference: Reference | None = None


class SCARCorrectiveSubmission(BaseModel):
    causes: list[SCARConfirmedCause] = Field(min_length=2, max_length=30)
    actions: list[SCARImplementedAction] = Field(min_length=2, max_length=50)
    similar_scope_review: Reference


class SCARCorrectiveReview(SCARCorrectiveSubmission):
    version: ReplyVersion
    reply_version: ReplyVersion
    reviewed_by: uuid.UUID
    reviewed_by_name: str
    reviewed_at: AwareDatetime
    owner_names: dict[uuid.UUID, str]
    evidence_source: Literal["reviewer_confirmed"] = "reviewer_confirmed"


class SCARClosure(BaseModel):
    version: ReplyVersion
    issued_version: ReplyVersion
    reply_version: ReplyVersion
    verification_plan_version: ReplyVersion
    corrective_review_version: ReplyVersion
    containment_versions: list[ReplyVersion]
    signed_by: uuid.UUID
    signed_by_name: str
    signed_at: AwareDatetime
    resolution_summary: Reference
    monitoring_plan: Reference
    capa_id: uuid.UUID | None = None
    capa_no: str | None = None


class SCARFormalReopening(BaseModel):
    closure_version: ReplyVersion
    reason: Reference
    reopened_by: uuid.UUID
    reopened_at: AwareDatetime


class SCARRecurrence(BaseModel):
    prior_scar_id: uuid.UUID
    prior_scar_no: str
    occurred_at: AwareDatetime
    recorded_by: uuid.UUID


class SCARDraftSubmission(BaseModel):
    submitted_by: uuid.UUID
    submitted_at: AwareDatetime
    approver_id: uuid.UUID
    returned_at: AwareDatetime | None = None
    return_reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)] | None = None


class SCARSourceLink(BaseModel):
    type: str
    id: uuid.UUID


class SCARReportedCauseEvidence(BaseModel):
    kind: Reference
    reference: Reference
    equipment: Reference | None = None
    lot_no: Reference | None = None


class SCARReportedCause(BaseModel):
    cause_id: Reference
    kind: Literal["occurrence", "escape"]
    confirmation_status: Literal["confirmed", "hypothesis"]
    statement: Reference
    evidence: list[SCARReportedCauseEvidence] = Field(max_length=30)
    validation_plan: Reference | None = None
    validation_result: Reference | None = None


class SCARReportedAction(BaseModel):
    action_id: Reference
    cause_id: Reference | None = None
    description: Reference
    owner_id: uuid.UUID | None = None
    planned_on: date | None = None
    completed_on: date | None = None
    manufacturing_site: Reference
    evidence_reference: Reference | None = None


class SCARReportedScopeFinding(BaseModel):
    scope: Reference
    reason: Reference


class SCARReportedSimilarScope(BaseModel):
    reviewed_by: uuid.UUID
    included: list[SCARReportedScopeFinding] = Field(max_length=30)
    not_applicable: list[SCARReportedScopeFinding] = Field(max_length=30)


class SCARReportedDocument(BaseModel):
    document: Reference
    revision: Reference | None = None
    status: Literal["approved", "pending_approval", "not_applicable"]
    required: bool


class SCARReportedCorrectiveReview(BaseModel):
    reply_version: ReplyVersion
    reviewed_by: uuid.UUID
    reviewed_at: AwareDatetime
    root_causes: list[SCARReportedCause]
    corrective_actions: list[SCARReportedAction]
    similar_scope_review: SCARReportedSimilarScope
    document_updates: list[SCARReportedDocument]
    provenance: Literal["reviewer_confirmed"] = "reviewer_confirmed"


class SCARLegacyClosure(BaseModel):
    version: ReplyVersion
    closed_date: date
    resolution_summary: Reference
    signed_by: uuid.UUID | None = None
    signed_at: AwareDatetime | None = None
    reply_version: ReplyVersion | None = None
    verification_plan_version: ReplyVersion | None = None
    monitoring_plan: Reference | None = None
    provenance: Literal["legacy_record", "reviewer_confirmed"]


class SCARIssuanceHistory(BaseModel):
    draft: SCARDraftFacts = Field(default_factory=SCARDraftFacts)
    drafted_by: uuid.UUID | None = None
    draft_submissions: list[SCARDraftSubmission] = Field(default_factory=list)
    source_links: list[SCARSourceLink] = Field(default_factory=list)
    versions: list[SCARIssuedVersion] = Field(default_factory=list)
    content_revisions: list[SCARContentRevision] = Field(default_factory=list)
    deliveries: list[SCARDelivery] = Field(default_factory=list)
    deadline_changes: list[SCARApprovedDeadlineChange] = Field(default_factory=list)
    stage_receipts: list[SCARStageReceipt] = Field(default_factory=list)
    containment_records: list[SCARContainmentRecord] = Field(default_factory=list)
    corrective_reviews: list[SCARCorrectiveReview] = Field(default_factory=list)
    reported_corrective_reviews: list[SCARReportedCorrectiveReview] = Field(default_factory=list)
    closures: list[SCARClosure] = Field(default_factory=list)
    legacy_closures: list[SCARLegacyClosure] = Field(default_factory=list)
    reopenings: list[SCARFormalReopening] = Field(default_factory=list)
    recurrence: SCARRecurrence | None = None
    issue_request_key: str | None = None
    issue_request_digest: str | None = None


class SCARReplyEvidenceRef(BaseModel):
    source_inspection_id: uuid.UUID
    lot_no: Reference
    file: Reference


class SCARReplyFeedback(BaseModel):
    reason: str
    resubmission_due_at: datetime
    responsible_user_id: uuid.UUID
    responsible_user_name: str
    reviewed_by: uuid.UUID
    reviewed_at: datetime


class SCARReplyVersion(BaseModel):
    version: ReplyVersion
    content: str
    provenance: Literal["historical_text", "recorded_text", "manual_record"]
    replaces_reply_version: ReplyVersion | None = None
    recorded_by: uuid.UUID | None = None
    recorded_by_name: str | None = None
    recorded_at: datetime | None = None
    manufacturing_site: str | None = None
    supplier_responder: str | None = None
    received_at: datetime | None = None
    channel: str | None = None
    source_message_id: str | None = None
    evidence_refs: list[str | SCARReplyEvidenceRef] = Field(default_factory=list)
    review_feedback: SCARReplyFeedback | None = None
    root_causes: list[SCARReportedCause] = Field(default_factory=list, max_length=30)


class SCARVerificationCriteria(BaseModel):
    start_on: date
    end_on: date
    manufacturing_site: Reference
    part_no: Reference
    part_revision: Reference
    distinct_lot_count: Annotated[int, Field(ge=1, le=40)]
    samples_per_lot: Annotated[int, Field(ge=1)]
    max_out_of_spec_per_lot: Annotated[int, Field(ge=0)]
    requires_first_article: bool


class SCARVerificationPlan(SCARVerificationCriteria):
    version: ReplyVersion
    reply_version: ReplyVersion
    approved_by: uuid.UUID
    approved_at: datetime
    reason: str | None = None
    original_inspection_id: uuid.UUID
    original_lot: str
    data_source: Literal["iqc"] = "iqc"


class SCARVerificationBatchRef(BaseModel):
    inspection_id: uuid.UUID
    manufacturing_site: Reference
    part_revision: Reference
    traceability_reference: Reference
    first_article_item_id: uuid.UUID | None = None


class SCARFirstArticleMeasurement(BaseModel):
    measurement_id: uuid.UUID
    sequence_no: int
    measured_value: float | None = None
    attribute_result: str | None = None


class SCARFirstArticleEvidence(BaseModel):
    item_id: uuid.UUID
    item_name: str
    passed: bool
    spec_lower: float | None = None
    spec_upper: float | None = None
    measurements: list[SCARFirstArticleMeasurement]


class SCARVerificationBatch(SCARVerificationBatchRef):
    inspection_no: str
    lot_no: str
    inspected_on: date
    judged_by: uuid.UUID
    judged_at: datetime
    inspection_result: Literal["accepted", "rejected"]
    sample_quantity: int
    out_of_spec_quantity: int
    first_article: SCARFirstArticleEvidence | None = None
    scope_source: Literal["reviewer_confirmed"] = "reviewer_confirmed"


class SCAREffectiveness(BaseModel):
    reply_version: ReplyVersion
    plan_version: ReplyVersion
    result: Literal["passed", "failed"]
    verified_by: uuid.UUID
    verified_at: datetime
    batches: list[SCARVerificationBatch]
    reason: str | None = None
    follow_up_required: bool = False


class SCARVerificationHistory(BaseModel):
    plans: list[SCARVerificationPlan] = Field(default_factory=list)
    runs: list[SCAREffectiveness] = Field(default_factory=list)


class SCARCreate(SCARDraftFacts):
    supplier_id: uuid.UUID
    source_type: Literal["iqc", "complaint", "rma", "manual", "audit_finding"]
    source_id: uuid.UUID | None = None
    description: str
    product_line_code: str | None = None
    requested_action: str | None = None
    due_date: date | None = None
    prior_scar_id: uuid.UUID | None = None
    recurrence_at: AwareDatetime | None = None


class SCARUpdate(SCARDraftFacts):
    description: str | None = None
    requested_action: str | None = None
    due_date: date | None = None
    deadline_change: SCARDeadlineChange | None = None
    revision_reason: Reference | None = None


class SCARResponse(BaseModel):
    scar_id: uuid.UUID
    scar_no: str
    supplier_id: uuid.UUID
    supplier_name: str | None = None
    supplier_no: str | None = None
    source_type: str
    source_id: uuid.UUID | None
    description: str
    product_line_code: str | None
    requested_action: str | None
    supplier_response: str | None
    status: str
    capa_ref_id: uuid.UUID | None
    resolution_summary: str | None
    issued_by: uuid.UUID | None
    issued_date: date | None
    due_date: date | None
    closed_date: date | None
    created_at: datetime
    updated_at: datetime


class SCARDetailResponse(SCARResponse):
    factory_id: uuid.UUID
    manufacturing_site: str | None = None
    part_no: str | None = None
    part_revision: str | None = None
    process_scope: str | None = None
    lot_numbers: list[str] = Field(default_factory=list)
    affected_lots: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    sources: list["SCARSourceLink"] = Field(default_factory=list)
    pending_checks: list[str] = Field(default_factory=list)
    supplier_contact_email: str | None = None
    supplier_contact_name: str | None = None
    drafted_by: uuid.UUID | None = None
    draft_submissions: list[SCARDraftSubmission] = Field(default_factory=list)
    issued_versions: list[SCARIssuedVersion | SCARContentRevision] = Field(default_factory=list)
    deliveries: list[SCARDelivery] = Field(default_factory=list)
    milestones: list[SCARMilestone] = Field(default_factory=list)
    deadline_change_history: list[SCARApprovedDeadlineChange] = Field(default_factory=list)
    stage_receipts: list[SCARStageReceipt] = Field(default_factory=list)
    containment: SCARContainmentRecord | None = None
    containment_history: list[SCARContainmentRecord] = Field(default_factory=list)
    corrective_review: SCARCorrectiveReview | None = None
    corrective_review_history: list[SCARCorrectiveReview] = Field(default_factory=list)
    closure: SCARClosure | SCARLegacyClosure | None = None
    closure_history: list[SCARClosure | SCARLegacyClosure] = Field(default_factory=list)
    reopen_reason: str | None = None
    prior_scar_id: uuid.UUID | None = None
    recurrence: SCARRecurrence | None = None
    reply_versions: list[SCARReplyVersion] = Field(default_factory=list)
    verification_plan: SCARVerificationPlan | None = None
    verification_plan_history: list[SCARVerificationPlan] = Field(default_factory=list)
    effectiveness: SCAREffectiveness | None = None
    effectiveness_history: list[SCAREffectiveness] = Field(default_factory=list)
    root_causes: list[SCARReportedCause] = Field(default_factory=list)
    corrective_actions: list[SCARReportedAction] = Field(default_factory=list)
    similar_scope_review: SCARReportedSimilarScope | None = None


class SCARListResponse(BaseModel):
    items: list[SCARResponse]
    total: int
    page: int
    page_size: int


class SCARTransitionRequest(BaseModel):
    action: Literal[
        "submit", "return_draft", "issue", "start", "respond", "record_containment_supplement", "record_effectiveness_submission", "approve_verification_plan",
        "record_corrective_review",
        "verify", "reject", "close", "reopen",
    ]
    supplier_response: str | None = None
    resolution_summary: str | None = None
    reply_version: ReplyVersion | None = None
    replaces_reply_version: ReplyVersion | None = None
    manufacturing_site: Reference | None = None
    supplier_responder: Reference | None = None
    received_at: AwareDatetime | None = None
    channel: Reference | None = None
    source_message_id: Reference | None = None
    evidence_refs: list[Reference | SCARReplyEvidenceRef] = Field(default_factory=list, max_length=50)
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)] | None = None
    resubmission_due_at: AwareDatetime | None = None
    responsible_user_id: uuid.UUID | None = None
    verification_plan: SCARVerificationCriteria | None = None
    expected_plan_version: ReplyVersion | None = None
    verification_plan_version: ReplyVersion | None = None
    verification_batches: list[SCARVerificationBatchRef] = Field(default_factory=list, max_length=40)
    recipient: SCARRecipient | None = None
    owner_id: uuid.UUID | None = None
    approver_id: uuid.UUID | None = None
    deadlines: SCARDeadlines | None = None
    delivery_reference: Reference | None = None
    handed_over_at: AwareDatetime | None = None
    stage: SCARStage | None = None
    containment: SCARContainmentSubmission | None = None
    expected_containment_version: ReplyVersion | None = None
    corrective_review: SCARCorrectiveSubmission | None = None
    root_causes: list[SCARReportedCause] | None = Field(default=None, max_length=30)
    corrective_actions: list[SCARReportedAction] | None = Field(default=None, max_length=30)
    similar_scope_review: SCARReportedSimilarScope | None = None
    document_updates: list[SCARReportedDocument] | None = Field(default=None, max_length=30)
    expected_corrective_review_version: ReplyVersion | None = None
    monitoring_plan: Reference | None = None
    prior_closure_version: ReplyVersion | None = None

    @field_validator("containment", mode="before")
    @classmethod
    def parse_containment_submission(cls, value: object, info: ValidationInfo) -> object:
        # Older review requests sometimes carried a containment summary as an extra field.
        action = info.data.get("action")
        if action == "record_containment_supplement" or (action == "respond" and info.data.get("stage") == "containment"):
            return value
        return None


class SCARLinkCAPARequest(BaseModel):
    capa_ref_id: uuid.UUID
