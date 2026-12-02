from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.complaint_evidence import ApprovedFMEAReference, Explanation, Reference


Quantity = Annotated[int, Field(ge=0, le=2147483647, strict=True)]
PositiveQuantity = Annotated[int, Field(gt=0, le=2147483647, strict=True)]
ReturnMethod = Literal["physical_return", "samples_only", "documents_only"]
ReceiptException = Literal["authorization_pending", "authorization_expired", "authorization_not_yet_effective",
                           "address_mismatch", "address_unverified",
                           "out_of_scope", "excess_quantity", "damaged_package"]


class RMAAuthorizationRequest(BaseModel):
    method: ReturnMethod
    reason: Explanation
    authorized_qty: Quantity
    serial_numbers: list[Reference] = Field(default_factory=list, max_length=2000)
    receiving_address: Reference | None = None
    valid_from: date | None = None
    valid_until: date

    @field_validator("method", mode="before")
    @classmethod
    def canonical_method(cls, value):
        return "physical_return" if value == "客户退回" else value


class RMAAuthorization(RMAAuthorizationRequest):
    authorization_id: UUID
    approved_by: UUID
    approved_at: datetime
    customer_id: UUID
    product_id: str | None
    product_revision: str | None
    batch_no: str | None


class RMAReceiptRequest(BaseModel):
    receipt_reference: Reference
    tracking_number: Reference
    received_at: AwareDatetime
    quantity: PositiveQuantity
    serial_numbers: list[Reference] = Field(min_length=1, max_length=2000)
    batch_no: Reference | None = None
    receiving_address: Reference | None = None
    warehouse_location: Reference
    package_damaged: bool = False


class RMAUnit(BaseModel):
    serial_number: str
    location: str | None = None
    received_at: datetime | None = None
    received_by: UUID | None = None
    receipt_reference: str | None = None
    accepted: bool
    exception_status: Literal["pending_review"] | None = None
    exception_reason: ReceiptException | None = None
    quarantine_label: str | None = None
    warehouse_custodian_id: UUID | None = None


class RMAReceipt(RMAReceiptRequest):
    receipt_id: UUID
    received_by: UUID
    exception_reason: ReceiptException | None = None
    accepted_qty: int
    units: list[RMAUnit]


class RMAInventoryState(BaseModel):
    quarantined_qty: int | None
    pending_confirmation_qty: int = 0
    pending_confirmation: bool = False
    available_qty: int = 0


class RMAQuarantineRequest(BaseModel):
    serial_numbers: list[Reference] = Field(min_length=1, max_length=2000)
    location: Reference
    label: Reference
    execution_reference: Reference
    execution_mode: Literal["manual", "integrated"]
    executed_at: AwareDatetime | None = None
    requested_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def requires_actual_evidence(self):
        if self.execution_mode == "manual" and (self.executed_at is None or self.requested_at is not None):
            raise ValueError("手工隔离须提供实际执行时间")
        if self.execution_mode == "integrated" and (self.requested_at is None or self.executed_at is not None):
            raise ValueError("集成隔离应登记请求时间，实际结果由外部回执确认")
        return self


class RMAInventoryAckRequest(BaseModel):
    acknowledgement_id: Reference
    execution_reference: Reference
    status: Literal["succeeded", "failed", "timed_out"]
    recorded_at: AwareDatetime


class RMAInventoryAck(RMAInventoryAckRequest):
    recorded_by: UUID


class RMAQuarantine(RMAQuarantineRequest):
    requested_by: UUID
    acknowledgements: list[RMAInventoryAck] = Field(default_factory=list)


class RMALabTransferRequest(BaseModel):
    serial_numbers: list[Reference] = Field(min_length=1, max_length=2000)
    destination: Reference
    reference: Reference
    handed_over_at: AwareDatetime


class RMALabTransfer(RMALabTransferRequest):
    handed_over_by: UUID


class RMAAnalysisRequest(BaseModel):
    observed_symptom: Explanation
    serial_numbers: list[Reference] = Field(max_length=2000)
    condition: Explanation
    method: Explanation
    raw_values: list[Explanation] = Field(max_length=2000)
    outcome: Literal["reproduced", "no_fault_found", "insufficient_data"]
    follow_up: Explanation
    evidence_reference: Reference
    origin: Literal["incoming", "field"] | None = None

    @model_validator(mode="after")
    def conclusive_result_requires_measurement(self):
        if self.outcome != "insufficient_data" and (not self.serial_numbers or not self.raw_values):
            raise ValueError("有结论的分析须保留已核对样件与原始测量值")
        return self


class RMAAnalysisDeliveryRequest(BaseModel):
    audience: Literal["customer", "internal"]
    version: PositiveQuantity
    mode: Literal["reference_only"]
    delivered_at: AwareDatetime
    receipt_reference: Reference


class RMAAnalysisDelivery(RMAAnalysisDeliveryRequest):
    recorded_by: UUID
    recorded_at: datetime


class RMAAnalysis(RMAAnalysisRequest):
    analysis_id: UUID
    version: int
    analyst_id: UUID
    recorded_at: datetime
    deliveries: list[RMAAnalysisDelivery] = Field(default_factory=list)


class RMAResponsibilityRequest(BaseModel):
    responsibility: Literal["internal", "supplier", "transport", "customer_misuse", "unknown"]
    serial_numbers: list[Reference] = Field(min_length=1, max_length=2000)
    evidence: Explanation
    evidence_reference: Reference
    follow_up_owner_id: UUID
    follow_up_reference: Reference | None = None
    analysis_id: UUID | None = None
    supersedes_decision_id: UUID | None = None


class RMAResponsibility(RMAResponsibilityRequest):
    decision_id: UUID
    approved_by: UUID
    approved_at: datetime


DispositionMethod = Literal["scrap", "retain_sample", "return_to_customer", "rework", "replace"]


class RMADispositionApprovalRequest(BaseModel):
    decision_reference: Reference
    method: DispositionMethod
    serial_numbers: list[Reference] = Field(min_length=1, max_length=2000)
    quantity: PositiveQuantity


class RMADispositionApproval(RMADispositionApprovalRequest):
    approved_by: UUID
    approved_at: datetime


class RMADispositionRequest(RMADispositionApprovalRequest):
    execution_reference: Reference
    executed_at: AwareDatetime
    location: Reference | None = None
    custodian_id: UUID | None = None

    @model_validator(mode="after")
    def retain_sample_requires_custody(self):
        if self.method == "retain_sample" and not (self.location and self.custodian_id):
            raise ValueError("留样执行须记录实际样件位置和保管人")
        return self


class RMADisposition(RMADispositionRequest):
    executed_by: UUID


class RMACompensationRequest(BaseModel):
    quantity: PositiveQuantity
    decision_reference: Reference
    execution_reference: Reference


class RMACompensation(RMACompensationRequest):
    recorded_by: UUID
    recorded_at: datetime


class RMAFormalClosureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conclusion: Explanation


class RMAFormalClosure(RMAFormalClosureRequest):
    approved_by: UUID
    approved_at: datetime
    received_qty: PositiveQuantity
    disposed_qty: PositiveQuantity
    receipt_references: list[str]
    disposition_references: list[str]
    analysis_ids: list[UUID]
    responsibility_decision_ids: list[UUID]


class RMAWorkflow(BaseModel):
    product_revision: str | None = None
    customer_site: str | None = None
    fmea_reference: ApprovedFMEAReference | None = None
    authorization: RMAAuthorization | None = None
    receipts: list[RMAReceipt] = Field(default_factory=list)
    receipt_keys: dict[str, UUID] = Field(default_factory=dict)
    legacy_unit: RMAUnit | None = None
    quarantine_requests: list[RMAQuarantine] = Field(default_factory=list)
    lab_transfers: list[RMALabTransfer] = Field(default_factory=list)
    analysis_records: list[RMAAnalysis] = Field(default_factory=list)
    responsibility_decisions: list[RMAResponsibility] = Field(default_factory=list)
    disposition_approvals: list[RMADispositionApproval] = Field(default_factory=list)
    dispositions: list[RMADisposition] = Field(default_factory=list)
    disposition_keys: dict[str, str] = Field(default_factory=dict)
    compensations: list[RMACompensation] = Field(default_factory=list)
    closure: RMAFormalClosure | None = None
