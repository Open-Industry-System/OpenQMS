from datetime import datetime
from typing import Annotated, Dict, List, Literal, Optional
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, FiniteFloat, StringConstraints, computed_field, field_validator, model_validator


SampleIdentity = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Unit = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]
EvidenceText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class CapabilityCriterion(BaseModel):
    version: SampleIdentity
    method: Literal["capability_index", "batch_conformance"] | None = None
    index: Literal["cp", "cpk", "cpu", "cpl", "pp", "ppk", "ppu", "ppl"] | None = None
    threshold: FiniteFloat | None = Field(default=None, gt=0)
    minimum_sample_count: int = Field(ge=2)
    customer_authorization: EvidenceText | None = None

    @model_validator(mode="after")
    def check_basis(self):
        if self.method != "batch_conformance" and (self.index is None or self.threshold is None):
            raise ValueError("项目能力准则须提供适用指数和门槛")
        return self

# ============ InspectionCharacteristic ============

class InspectionCharacteristicCreate(BaseModel):
    product_line: str = Field(default="DC-DC-100")
    process_name: str = Field(..., min_length=1, max_length=100)
    characteristic_name: str = Field(..., min_length=1, max_length=100)
    unit: Unit | None = None
    spec_upper: FiniteFloat | None = None
    spec_lower: FiniteFloat | None = None
    spec_version: SampleIdentity | None = None
    rules_version: SampleIdentity | None = None
    product_no: SampleIdentity | None = None
    capability_criterion: CapabilityCriterion | None = None
    control_plan_version_id: UUID | None = None
    control_plan_item_id: UUID | None = None
    gauge_id: UUID | None = None
    measurement_method: SampleIdentity | None = None
    sampling_frequency: SampleIdentity | None = None
    msa_required: bool = False
    target_value: Optional[float] = None
    chart_type: str = Field(..., pattern="^(xbar_r|imr|histogram|p|np|c|u)$")
    subgroup_size: int = Field(default=5, ge=1, le=10)
    rules_config: Optional[Dict[str, bool]] = None

class InspectionCharacteristicUpdate(BaseModel):
    process_name: Optional[str] = None
    characteristic_name: Optional[str] = None
    spec_upper: FiniteFloat | None = None
    spec_lower: FiniteFloat | None = None
    spec_version: SampleIdentity | None = None
    rules_version: SampleIdentity | None = None
    capability_criterion: CapabilityCriterion | None = None
    target_value: Optional[float] = None
    chart_type: Optional[str] = None
    subgroup_size: Optional[int] = Field(default=None, ge=1, le=10)
    rules_config: Optional[Dict[str, bool]] = None
    control_limits_locked: Optional[bool] = None


class InspectionCharacteristicOut(BaseModel):
    ic_id: UUID
    ic_code: str
    factory_id: UUID
    product_line: str
    process_name: str
    characteristic_name: str
    unit: str | None = None
    spec_upper: float | None
    spec_lower: float | None
    spec_version: str | None = None
    rules_version: str | None = None
    product_no: str | None = None
    capability_criterion: CapabilityCriterion | None = None
    plan_binding: dict | None = Field(default=None, exclude=True)
    target_value: Optional[float]
    chart_type: str
    subgroup_size: int
    control_limits_locked: bool
    rules_config: Dict[str, bool]
    created_by_id: UUID
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}

    @computed_field
    @property
    def control_plan_version_id(self) -> str | None:
        return (self.plan_binding or {}).get("control_plan_version_id")

    @computed_field
    @property
    def control_plan_item_id(self) -> str | None:
        return (self.plan_binding or {}).get("control_plan_item_id")

    @computed_field
    @property
    def gauge_id(self) -> str | None:
        return (self.plan_binding or {}).get("gauge_id")

    @computed_field
    @property
    def measurement_method(self) -> str | None:
        return (self.plan_binding or {}).get("measurement_method")

    @computed_field
    @property
    def sampling_frequency(self) -> str | None:
        return (self.plan_binding or {}).get("sampling_frequency")

    @computed_field
    @property
    def msa_required(self) -> bool:
        return (self.plan_binding or {}).get("msa_required", False)


class InspectionCharacteristicListResponse(BaseModel):
    items: List[InspectionCharacteristicOut]
    total: int
    page: int
    page_size: int


# ============ Sample Batch / Values ============

class SampleValueCreate(BaseModel):
    sequence_no: int = Field(..., ge=1)
    value: float


class SampleMeasurements(BaseModel):
    values: List[FiniteFloat] = Field(default_factory=list)
    inspected_count: Optional[int] = Field(default=None, ge=1)
    defect_count: Optional[int] = Field(default=None, ge=0)

    @field_validator("values", mode="before")
    @classmethod
    def require_numeric_values(cls, values):
        if isinstance(values, (list, tuple)) and any(isinstance(value, bool) for value in values):
            raise ValueError("计量样本须使用实际数值")
        return values


class SampleBatchCreate(SampleMeasurements):
    batch_no: str = Field(..., min_length=1, max_length=50)
    sampled_at: datetime
    sample_record_id: SampleIdentity | None = None
    sample_key: SampleIdentity | None = None
    unit: Unit | None = None
    equipment: SampleIdentity | None = None
    source: Literal["manual"] = "manual"


class SPCCorrection(SampleMeasurements):
    reason: EvidenceText


class SampleBatchOut(BaseModel):
    batch_id: UUID
    ic_id: UUID
    batch_no: str
    sampled_at: datetime
    subgroup_size: int
    sample_record_id: str | None = None
    replaces_batch_id: UUID | None = None
    created_at: datetime | None = None
    values: List[float]
    inspected_count: Optional[int] = None
    defect_count: Optional[int] = None

    model_config = {"from_attributes": True}


# ============ Chart Data ============

class ChartDataPoint(BaseModel):
    batch_index: int
    batch_id: UUID | None = None
    batch_no: str
    sampled_at: datetime
    x_value: Optional[float] = None  # subgroup mean or individual value
    r_value: Optional[float] = None  # subgroup range or moving range
    alarm_flags: List[int] = []
    range_alarm_flags: List[int] = []


class ControlLimits(BaseModel):
    ucl: Optional[float] = None
    lcl: Optional[float] = None
    cl: Optional[float] = None
    r_ucl: Optional[float] = None
    r_lcl: Optional[float] = None
    r_cl: Optional[float] = None
    ucl_list: Optional[List[float | None]] = None
    lcl_list: Optional[List[float]] = None
    status: Literal["insufficient_subgroups", "zero_variation"] | None = None


# ============ Control Limit Snapshots ============

class ControlLimitSnapshotOut(BaseModel):
    snapshot_id: UUID
    ic_id: UUID
    ucl: float
    lcl: float
    cl: float
    r_ucl: Optional[float] = None
    r_lcl: Optional[float] = None
    r_cl: Optional[float] = None
    version_no: int
    is_active: bool
    is_locked: bool
    calculated_at: datetime
    created_at: datetime
    baseline_evidence: dict | None = None
    control_plan_version_id: UUID | None = None

    model_config = {"from_attributes": True}


class ChartDataResponse(BaseModel):
    chart_type: str
    data_points: List[ChartDataPoint]
    limits: ControlLimits
    total_batches: int
    active_snapshot: Optional[ControlLimitSnapshotOut] = None


# ============ Capability ============

class CapabilityResponse(BaseModel):
    cp: float | None = None
    cpk: float | None = None
    cpu: float | None = None
    cpl: float | None = None
    pp: float | None = None
    ppk: float | None = None
    ppu: float | None = None
    ppl: float | None = None
    cm: float | None = None
    cmk: float | None = None
    theoretical_ppm: float | None = None
    actual_ppm: float | None = None
    observed_nonconforming_count: int | None = None
    observed_sample_count: int | None = None
    spec_version: str | None = None
    status: Literal["pending_evaluation", "达标", "未达标"]
    reason: str | None = None
    criterion: CapabilityCriterion | None = None
    source: dict | None = None
    alternative_evidence: dict | None = None
    grade: str
    advice: str


# ============ Alarms ============

class SPCReactionRequest(BaseModel):
    containment: EvidenceText
    affected_batches: list[SampleIdentity] = Field(min_length=1, max_length=100)
    cause: EvidenceText
    owner: EvidenceText
    due_at: AwareDatetime
    recheck_reference: EvidenceText
    recovery_evidence: EvidenceText
    expected_version: int | None = Field(default=None, ge=1)


class SPCReactionOut(SPCReactionRequest):
    version: int
    recorded_by_id: UUID
    recorded_at: AwareDatetime
    plans: list[dict] = Field(default_factory=list)
    review_reason: str | None = None


class SPCAlarmReview(BaseModel):
    reaction_version: int = Field(ge=1)
    reason: EvidenceText


class SPCAlarmOut(BaseModel):
    alarm_id: UUID
    ic_id: UUID
    batch_id: Optional[UUID]
    sampled_at: datetime | None = None
    control_limit_snapshot_id: UUID | None = None
    previous_alarm_id: UUID | None = None
    reaction: SPCReactionOut | None = None
    closed_at: datetime | None = None
    closed_by_id: UUID | None = None
    rule_no: int
    series: Literal["main", "range"] | None = None
    rules_version: str | None = None
    triggered_at: datetime
    severity: str
    status: str
    linked_capa_id: Optional[UUID]
    linked_fmea_node_id: Optional[UUID] = None
    fmea_recommendations: list | None = None
    confirmed_fmea_id: Optional[UUID] = None
    confirmed_fmea_node_id: Optional[str] = None
    acknowledged_by_id: Optional[UUID]
    acknowledged_at: Optional[datetime]

    model_config = {"from_attributes": True}

    @computed_field
    @property
    def limit_snapshot_id(self) -> UUID | None:
        return self.control_limit_snapshot_id

    @computed_field
    @property
    def rule_version(self) -> str | None:
        return self.rules_version


class SPCAlarmListResponse(BaseModel):
    items: List[SPCAlarmOut]
    total: int
    page: int
    page_size: int


# ============ External Ingestion ============

class ExternalDataIngestion(BaseModel):
    ic_code: SampleIdentity
    batch_no: str = Field(min_length=1, max_length=50)
    values: List[Annotated[FiniteFloat, Field(strict=True)]] = Field(min_length=1, max_length=10)
    sampled_at: datetime
    sample_record_id: SampleIdentity | None = None


# ============ FMEA Match Recommendation ============

class FMEAMatchOut(BaseModel):
    node_id: str
    name: str
    node_type: str
    fmea_id: str
    document_no: str
    match_source: str
    match_score: float
    rpn: int | None = None
    ap: str | None = None
    severity: int | None = None
    occurrence: int | None = None
    detection: int | None = None
    path: str
    cause_preview: list[str]
    control_count: int


class FMEAMatchResponse(BaseModel):
    alarm_id: str
    ic_code: str
    process_name: str
    characteristic_name: str
    recommendations: list[FMEAMatchOut]
    has_confirmed: bool
    confirmed_fmea_id: str | None = None
    confirmed_fmea_node_id: str | None = None
    confirmed_fmea_version_id: str | None = None


class ConfirmFMEARequest(BaseModel):
    fmea_id: UUID  # FMEA 文档 ID
    node_id: str   # FMEA 节点 ID（成对使用）
