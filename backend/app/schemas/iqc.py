import uuid
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import AliasPath, AwareDatetime, BaseModel, Field, FiniteFloat, StringConstraints, field_validator

# ─── Material ───

class IqcMaterialCreate(BaseModel):
    part_no: str
    part_name: str
    part_spec: str | None = None
    material_type: str = "raw"
    default_aql: float | None = None
    default_inspection_level: str | None = None
    unit: str | None = None
    product_line_code: str = "DC-DC-100"

    @field_validator("part_no", "part_name")
    @classmethod
    def not_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("must not be empty")
        return v.strip()


class IqcMaterialUpdate(BaseModel):
    part_name: str | None = None
    part_spec: str | None = None
    material_type: str | None = None
    default_aql: float | None = None
    default_inspection_level: str | None = None
    unit: str | None = None
    product_line_code: str | None = None
    status: str | None = None


class IqcMaterialResponse(BaseModel):
    material_id: uuid.UUID
    part_no: str
    part_name: str
    part_spec: str | None
    material_type: str
    default_aql: float | None
    default_inspection_level: str | None
    unit: str | None
    product_line_code: str
    status: str
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class IqcMaterialListResponse(BaseModel):
    items: list[IqcMaterialResponse]
    total: int
    page: int
    page_size: int


# ─── Template Items ───

class IqcTemplateItemCreate(BaseModel):
    sort_order: int = 0
    category: str
    item_name: str
    inspection_method: str | None = None
    inspect_type: str = "attribute"
    spec_upper: float | None = None
    spec_lower: float | None = None
    target_value: float | None = None
    unit: str | None = None
    sample_size: int | None = None
    aql_level: float | None = None


class IqcTemplateItemResponse(BaseModel):
    item_id: uuid.UUID
    template_id: uuid.UUID
    sort_order: int
    category: str
    item_name: str
    inspection_method: str | None
    inspect_type: str
    spec_upper: float | None
    spec_lower: float | None
    target_value: float | None
    unit: str | None
    sample_size: int | None
    aql_level: float | None

    model_config = {"from_attributes": True}


# ─── Template ───

MAX_INSPECTION_ITEMS = 256
MAX_ITEM_READINGS = 2048
MAX_INSPECTION_READINGS = 4096


class IqcTemplateCreate(BaseModel):
    template_name: str
    material_id: uuid.UUID
    items: list[IqcTemplateItemCreate] = Field(default_factory=list, max_length=MAX_INSPECTION_ITEMS)


class IqcTemplateResponse(BaseModel):
    template_id: uuid.UUID
    template_name: str
    material_id: uuid.UUID
    version: int
    is_active: bool
    items: list[IqcTemplateItemResponse] = []
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class IqcTemplateListResponse(BaseModel):
    items: list[IqcTemplateResponse]
    total: int
    page: int
    page_size: int


# ─── Inspection Items (instance) ───

SampleLabel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
MeasurementUnit = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)]


class IqcSampleDefect(BaseModel):
    code: SampleLabel


class IqcMeasurementGaugeOption(BaseModel):
    gauge_id: uuid.UUID
    gauge_no: str
    name: str


class IqcItemMeasurementCreate(BaseModel):
    sequence_no: int = 1
    source_inspection_id: uuid.UUID | None = None
    measured_value: FiniteFloat | None = None
    attribute_result: str | None = None
    remark: str | None = Field(None, max_length=500)
    sample_id: SampleLabel | None = None
    position: SampleLabel | None = None
    defects: list[IqcSampleDefect] = Field(default_factory=list, max_length=8)
    unit: MeasurementUnit | None = None
    gauge_id: uuid.UUID | None = None
    requires_msa: bool = False
    msa_certificate_id: uuid.UUID | None = None


class IqcItemMeasurementResponse(BaseModel):
    measurement_id: uuid.UUID
    item_id: uuid.UUID
    sequence_no: int
    measured_value: float | None
    attribute_result: str | None
    remark: str | None
    sample_id: str | None = Field(None, validation_alias=AliasPath("evidence", "sample_id"))
    position: str | None = Field(None, validation_alias=AliasPath("evidence", "position"))
    defects: list[IqcSampleDefect] = Field(default_factory=list, validation_alias=AliasPath("evidence", "defects"))
    unit: str | None = Field(None, validation_alias=AliasPath("evidence", "unit"))
    normalized_value: float | None = Field(None, validation_alias=AliasPath("evidence", "normalized_value"))
    normalized_unit: str | None = Field(None, validation_alias=AliasPath("evidence", "normalized_unit"))
    gauge_id: uuid.UUID | None = Field(None, validation_alias=AliasPath("evidence", "gauge_id"))
    calibration_id: uuid.UUID | None = Field(None, validation_alias=AliasPath("evidence", "calibration_id"))
    calibration_reference: str | None = Field(None, validation_alias=AliasPath("evidence", "calibration_reference"))
    requires_msa: bool = Field(False, validation_alias=AliasPath("evidence", "requires_msa"))
    msa_certificate_id: uuid.UUID | None = Field(None, validation_alias=AliasPath("evidence", "msa_certificate_id"))
    recorded_by: uuid.UUID | None = Field(None, validation_alias=AliasPath("evidence", "recorded_by"))
    recorded_at: datetime | None = Field(None, validation_alias=AliasPath("evidence", "recorded_at"))

    model_config = {"from_attributes": True, "populate_by_name": True}


class IqcInspectionItemResponse(BaseModel):
    item_id: uuid.UUID
    inspection_id: uuid.UUID
    template_item_id: uuid.UUID | None
    sort_order: int
    category: str
    item_name: str
    inspect_type: str
    spec_upper: float | None
    spec_lower: float | None
    target_value: float | None
    spec_unit: str | None = None
    sample_size: int | None
    accept_no: int | None
    reject_no: int | None
    defect_qty: int
    result: str
    remark: str | None
    measurements: list[IqcItemMeasurementResponse] = []

    model_config = {"from_attributes": True}


class IqcInspectionItemUpdate(BaseModel):
    item_id: uuid.UUID
    defect_qty: int | None = None
    result: str | None = None
    remark: str | None = Field(None, max_length=500)
    measurements: list[IqcItemMeasurementCreate] | None = Field(None, max_length=MAX_ITEM_READINGS)
    append_measurements: bool = False


class IqcBatchItemUpdate(BaseModel):
    items: list[IqcInspectionItemUpdate] = Field(max_length=MAX_INSPECTION_ITEMS)


# ─── Inspection ───

PartRevision = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
ReceiptReference = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
InspectionLot = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]


class IqcInspectionCreate(BaseModel):
    supplier_id: uuid.UUID
    inspection_mode: str = "quick"
    material_id: uuid.UUID | None = None
    template_id: uuid.UUID | None = None
    part_no: str | None = None
    part_name: str | None = None
    part_revision: PartRevision | None = None
    lot_no: InspectionLot | None = None
    lot_qty: int | None = Field(default=None, gt=0)
    aql_level: float | None = None
    inspection_level: str = "II"
    inspection_date: date | None = None
    product_line_code: str | None = None
    erp_purchase_order_id: uuid.UUID | None = None
    purchase_order_no: ReceiptReference | None = None
    purchase_order_line: ReceiptReference | None = None
    receipt_no: ReceiptReference | None = None
    receipt_line: ReceiptReference | None = None
    supplier_site: ReceiptReference | None = None


class IqcInspectionUpdate(BaseModel):
    part_no: str | None = None
    part_name: str | None = None
    part_revision: PartRevision | None = None
    lot_no: InspectionLot | None = None
    lot_qty: int | None = Field(default=None, gt=0)
    inspection_date: date | None = None
    supplier_site: ReceiptReference | None = None
    receipt_verification_evidence: ReceiptReference | None = None
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)] | None = None


class IqcJudgmentDocument(BaseModel):
    inspection_id: uuid.UUID
    lot_no: str


class IqcJudgmentMeasurementEvidence(BaseModel):
    item_id: uuid.UUID
    gauge_id: uuid.UUID
    requires_msa: bool = False
    msa_certificate_id: uuid.UUID | None = None


class IqcInspectionJudge(BaseModel):
    inspection_result: str
    defect_qty: int = 0
    defect_description: str | None = None
    sample_qty: int | None = None
    has_safety_defect: bool = False
    confirmed_repeat: bool = False
    linked_customer_complaint_id: uuid.UUID | None = None
    decision_reason: str | None = None
    part_revision: PartRevision | None = None
    required_documents: list[IqcJudgmentDocument] = Field(default_factory=list)
    measurement_evidence: list[IqcJudgmentMeasurementEvidence] = Field(default_factory=list)


class IqcReinspectionRequest(BaseModel):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    source_lot_no: InspectionLot
    lot_no: InspectionLot
    quantity: int = Field(gt=0)
    scrapped_quantity: int = Field(ge=0)
    evidence_reference: ReceiptReference


class IqcScarLinkRequest(BaseModel):
    scar_id: uuid.UUID | None = None


class IqcCapaLinkRequest(BaseModel):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    lot_no: ReceiptReference


InventoryReference = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
InventoryReason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
InventoryQuantity = Annotated[int, Field(gt=0, le=2147483647, strict=True)]


class IqcInspectionConcession(BaseModel):
    reason: InventoryReason
    risk_assessment: InventoryReason
    purpose: InventoryReason
    part_revision: PartRevision
    lot_no: InventoryReference
    approved_quantity: InventoryQuantity
    valid_until: date
    marking_reference: InventoryReference
    customer_approval_required: bool
    customer_approval_status: Literal["approved", "pending", "not_required"]
    customer_approval_reference: InventoryReference | None = None
    customer_reference: InventoryReference | None = None


class IqcConcessionState(IqcInspectionConcession):
    authorization_id: uuid.UUID
    approved_by: uuid.UUID
    approved_at: datetime
    released_quantity: int
    remaining_quantity: int


class IqcInventoryRelease(BaseModel):
    lot_no: InventoryReference
    release_quantity: InventoryQuantity
    execution_mode: Literal["local", "erp"] = "local"
    authorization_id: uuid.UUID | None = None


class IqcInventoryReceipt(BaseModel):
    event_id: InventoryReference
    status: Literal["succeeded", "failed", "timeout"]
    lot_no: InventoryReference


class IqcReleaseReceipt(IqcInventoryReceipt):
    connection_id: uuid.UUID
    release_quantity: InventoryQuantity


class IqcInventoryHold(BaseModel):
    lot_no: InventoryReference
    quantity: InventoryQuantity
    reason: InventoryReason


class IqcDispositionCreate(IqcInventoryHold):
    type: Literal["return", "scrap", "sort", "rework"]
    reference: InventoryReference


class IqcDispositionReceipt(IqcInventoryReceipt):
    quantity: InventoryQuantity
    reference: InventoryReference | None = None


class IqcCustomerNotice(BaseModel):
    shipment_number: InventoryReference
    customer_reference: InventoryReference
    delivery_state: Literal["sent"]
    sent_at: AwareDatetime
    delivery_reference: InventoryReference


class IqcReleaseState(BaseModel):
    release_id: uuid.UUID
    state: Literal["pending_confirmation", "released", "superseded"]
    lot_no: str
    execution_mode: Literal["local", "erp"]
    connection_id: uuid.UUID | None = None
    requested_quantity: int
    released_quantity: int
    available_quantity: int
    requested_by: uuid.UUID
    requested_at: datetime
    executed_by: uuid.UUID | None = None
    executed_at: datetime | None = None
    receipt_reference: str | None = None


class IqcContainmentState(BaseModel):
    state: Literal["held", "pending_confirmation", "unverified", "released", "disposed"]
    quantity: float | None
    available_quantity: int
    location_code: str | None = None
    container_ids: list[str] = Field(default_factory=list)
    work_order_numbers: list[str] = Field(default_factory=list)
    shipment_numbers: list[str] = Field(default_factory=list)
    customer_notice: IqcCustomerNotice | None = None


class IqcDispositionState(BaseModel):
    disposition_id: uuid.UUID
    state: Literal["pending_confirmation", "executed"]
    type: Literal["return", "scrap", "sort", "rework"]
    lot_no: str
    reference: str
    quantity: int
    executed_quantity: int
    held_quantity: int
    available_quantity: int
    executed_by: uuid.UUID | None = None
    executed_at: datetime | None = None


class IqcReceiptSourceResponse(BaseModel):
    erp_purchase_order_id: uuid.UUID
    purchase_order_no: str
    purchase_order_line: str
    receipt_no: str
    receipt_line: str
    supplier_site: str | None
    part_revision: str | None
    lot_no: str | None
    factory_id: uuid.UUID
    product_line_code: str
    received_on: date | None
    recorded_by: uuid.UUID | None
    verification_status: Literal["verified", "pending_verification"]
    verification_issues: list[str]


class IqcInspectionResponse(BaseModel):
    inspection_id: uuid.UUID
    inspection_no: str
    supplier_id: uuid.UUID
    inspection_mode: str
    material_id: uuid.UUID | None
    template_id: uuid.UUID | None
    part_no: str | None
    part_name: str | None
    part_revision: str | None = None
    lot_no: str | None
    lot_qty: int | None
    sample_qty: int | None
    aql_level: str | None
    inspection_level: str | None
    sampling_standard: str | None
    code_letter: str | None
    accept_number: int | None
    reject_number: int | None
    inspection_result: str
    defect_qty: int
    defect_description: str | None
    status: str
    re_inspection: bool
    parent_inspection_id: uuid.UUID | None
    product_line_code: str | None
    linked_capa_id: uuid.UUID | None
    linked_scar_id: uuid.UUID | None
    judged_by: uuid.UUID | None
    judged_at: datetime | None
    has_safety_defect: bool = False
    inspection_date: date | None
    inspected_by: uuid.UUID | None
    receipt_source: IqcReceiptSourceResponse | None = Field(default=None, validation_alias=AliasPath("workflow_data", "receipt_source"))
    inspection_plan: dict | None = Field(default=None, validation_alias=AliasPath("workflow_data", "inspection_plan"))
    sampling_plan: dict | None = Field(default=None, validation_alias=AliasPath("workflow_data", "sampling_plan"))
    previous_exception_id: uuid.UUID | None = Field(
        default=None, validation_alias=AliasPath("workflow_data", "follow_up", "previous_inspection_id"),
    )
    items: list[IqcInspectionItemResponse] = []
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True, "populate_by_name": True}


class IqcInspectionListResponse(BaseModel):
    items: list[IqcInspectionResponse]
    total: int
    page: int
    page_size: int


class IqcInspectionJudgeResponse(IqcInspectionResponse):
    decision_reason: str | None = None


class IqcInspectionDetailResponse(IqcInspectionResponse):
    inventory_disposition: dict[str, int]
    release: IqcReleaseState | None = None
    containment: IqcContainmentState
    dispositions: list[IqcDispositionState] = Field(default_factory=list)
    concession: IqcConcessionState | None = None
    release_review_required: bool = False
    investigation_available: bool = False


class IqcConcessionResponse(IqcInspectionResponse):
    original_inspection_result: Literal["rejected"] = "rejected"
    concession: IqcConcessionState


class IqcSampleDefectCorrection(BaseModel):
    before: Annotated[int, Field(ge=0, le=2147483647, strict=True)]
    after: Annotated[int, Field(ge=0, le=2147483647, strict=True)]


class IqcAmendmentChange(BaseModel):
    model_config = {"extra": "forbid"}
    sample_defect_qty: IqcSampleDefectCorrection


class IqcAmendmentRequest(BaseModel):
    model_config = {"extra": "forbid"}
    change: IqcAmendmentChange
    reason: InventoryReason
    affected_lot: InventoryReference
    evidence_ref: InventoryReference
    expected_revision: Annotated[int, Field(ge=0, le=2147483647, strict=True)] = 0


class IqcImpactReview(BaseModel):
    task_id: uuid.UUID
    owner_id: uuid.UUID
    status: Literal["open"]
    release_references: list[str] = Field(default_factory=list)
    pending_release_ids: list[uuid.UUID] = Field(default_factory=list)
    disposition_references: list[str] = Field(default_factory=list)
    shipment_numbers: list[str] = Field(default_factory=list)
    work_order_numbers: list[str] = Field(default_factory=list)
    scar_ids: list[uuid.UUID] = Field(default_factory=list)


class IqcAmendmentResponse(BaseModel):
    amendment_id: uuid.UUID
    revision: int
    impact_review: IqcImpactReview | None


class IqcHistoryEvent(BaseModel):
    type: Literal["judgment", "reinspection", "hold", "release_request", "inventory_release", "concession",
                  "disposition", "disposition_receipt", "inventory_receipt", "customer_notice", "amendment"]
    inspection_id: uuid.UUID
    inspection_no: str
    actor_id: uuid.UUID | None
    actor_name: str | None = None
    occurred_at: datetime | None
    evidence: str
    result: str | None = None
    quantity: int | None = None
    receipt_status: str | None = None
    change: IqcAmendmentChange | None = None
    reason: str | None = None
    impact_review_task_id: uuid.UUID | None = None
    impact_review: IqcImpactReview | None = None


class IqcInspectionHistory(BaseModel):
    original_decision: IqcHistoryEvent | None
    events: list[IqcHistoryEvent]
    amendment_revision: int
    sample_defect_qty: int
    sample_qty: int | None
    can_amend: bool


# ─── AQL ───

class AqlCalculateRequest(BaseModel):
    lot_qty: int
    aql_level: float
    inspection_level: str = "II"
    sampling_standard: str = "GB/T 2828.1-2012"
    inspection_regime: str = "normal"


class AqlCalculateResponse(BaseModel):
    code_letter: str
    resolved_code_letter: str
    sample_size: int
    full_inspection: bool
    accept_number: int
    reject_number: int
    aql_level: float
    inspection_level: str
    sampling_standard: str
    inspection_regime: str
    table: str


# ─── Stats ───

class IqcStatsResponse(BaseModel):
    total_inspections: int
    accepted_count: int
    rejected_count: int
    concession_count: int
    acceptance_rate: float
    rejection_rate: float
