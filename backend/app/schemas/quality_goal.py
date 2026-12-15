import uuid
from datetime import date, datetime
from typing import Any

from pydantic import AwareDatetime, BaseModel, Field, field_validator


class QualityGoalCreate(BaseModel):
    parent_id: uuid.UUID | None = None
    level: int
    product_line_code: str | None = None
    name: str
    target_value: str
    unit: str
    period: str
    owner_id: uuid.UUID
    description: str | None = None
    definition: dict[str, Any] | None = None
    process_code: str | None = Field(default=None, max_length=100)

    @field_validator("level")
    @classmethod
    def validate_level(cls, v: int) -> int:
        if v not in (1, 2, 3):
            raise ValueError("level must be 1, 2, or 3")
        return v

    @field_validator("period")
    @classmethod
    def validate_period(cls, v: str) -> str:
        if v not in ("月度", "季度", "年度"):
            raise ValueError('period must be one of "月度", "季度", "年度"')
        return v


class QualityGoalUpdate(BaseModel):
    name: str | None = None
    target_value: str | None = None
    actual_value: str | None = None
    unit: str | None = None
    period: str | None = None
    owner_id: uuid.UUID | None = None
    description: str | None = None
    parent_id: uuid.UUID | None = None
    definition: dict[str, Any] | None = None
    process_code: str | None = Field(default=None, max_length=100)

    @field_validator("period")
    @classmethod
    def validate_period(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if v not in ("月度", "季度", "年度"):
            raise ValueError('period must be one of "月度", "季度", "年度"')
        return v


class QualityGoalResponse(BaseModel):
    goal_id: uuid.UUID
    doc_no: str
    parent_id: uuid.UUID | None
    level: int
    product_line_code: str | None
    name: str
    target_value: str
    actual_value: str | None
    unit: str
    period: str
    owner_id: uuid.UUID
    status: str
    approved_by: uuid.UUID | None
    approved_at: datetime | None
    reject_reason: str | None
    description: str | None
    data_source_formula: str | None = None
    factory_id: uuid.UUID | None = None
    definition: dict[str, Any] | None = None
    process_code: str | None = None
    version: int = 1
    latest_result_period: str | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class QualityGoalListResponse(BaseModel):
    items: list[QualityGoalResponse]
    total: int
    page: int
    page_size: int


class QualityGoalDecisionRequest(BaseModel):
    version: int | None = Field(default=None, ge=1)


class QualityGoalRejectRequest(QualityGoalDecisionRequest):
    reject_reason: str


class QualityGoalRevisionRequest(BaseModel):
    base_version: int = Field(ge=1)
    target_value: str = Field(max_length=50)
    effective_from: date
    effective_to: date | None = None
    change_reason: str = Field(max_length=2000)
    definition: dict[str, Any]


class CalculateQualityGoalResult(BaseModel):
    as_of: AwareDatetime


class ConfirmQualityGoalResult(BaseModel):
    result_id: uuid.UUID


class QualityGoalSource(BaseModel):
    module: str
    record_id: uuid.UUID


class QualityGoalAdjustment(BaseModel):
    actual_value: str
    unit: str
    numerator: int = Field(ge=0)
    denominator: int = Field(gt=0)
    reason: str = Field(min_length=1, max_length=2000)
    evidence: QualityGoalSource


class QualityGoalFollowUpPlan(BaseModel):
    result_id: uuid.UUID
    measures: str = Field(min_length=1, max_length=3000)
    resources: str = Field(min_length=1, max_length=2000)
    due_date: date
    evaluation_method: str = Field(min_length=1, max_length=2000)
    responsible_id: uuid.UUID
    customer_id: uuid.UUID | None = None
    customer_requirement_ref: str | None = None


class QualityGoalFollowUpExecution(BaseModel):
    evidence_refs: list[str] = Field(min_length=1, max_length=30)
    completed_at: AwareDatetime


class QualityGoalFollowUpVerification(BaseModel):
    result_id: uuid.UUID
    evidence_refs: list[str] = Field(min_length=1, max_length=30)
