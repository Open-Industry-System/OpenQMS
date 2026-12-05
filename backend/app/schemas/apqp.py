import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, Field, StringConstraints


ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class ProjectPlanData(BaseModel):
    part_no: ShortText | None = None
    drawing_revision: ShortText | None = None
    manufacturing_site: ShortText | None = None
    customer_requirement_version: ShortText | None = None
    project_owner_id: uuid.UUID | None = None
    gate_zero_required: bool | None = None
    gate_zero: dict[str, Any] | None = None
    checklist: dict[str, Any] | None = None
    stage_evidence: dict[str, Any] | None = None
    change_review: dict[str, Any] | None = None


class APQPProjectCreate(ProjectPlanData):
    project_name: str
    product_name: str
    product_line_code: str
    factory_id: uuid.UUID | None = None
    customer_name: str | None = None
    description: str | None = None
    target_sop_date: date | None = None
    team_members: list[dict] | None = None
    dfmea_id: uuid.UUID | None = None
    pfmea_id: uuid.UUID | None = None
    control_plan_id: uuid.UUID | None = None
    ppap_submission_id: uuid.UUID | None = None


class APQPProjectUpdate(ProjectPlanData):
    project_name: str | None = None
    product_name: str | None = None
    product_line_code: str | None = None
    factory_id: uuid.UUID | None = None
    customer_name: str | None = None
    description: str | None = None
    target_sop_date: date | None = None
    team_members: list[dict] | None = None
    dfmea_id: uuid.UUID | None = None
    pfmea_id: uuid.UUID | None = None
    control_plan_id: uuid.UUID | None = None
    ppap_submission_id: uuid.UUID | None = None


class APQPProjectResponse(ProjectPlanData):
    project_id: uuid.UUID
    factory_id: uuid.UUID
    project_code: str
    project_name: str
    product_name: str
    product_line_code: str
    customer_name: str | None = None
    description: str | None = None
    target_sop_date: date | None = None
    team_members: list | None = None

    current_phase: int
    phase_name: str
    phase_status: str | None = None
    project_status: str

    phase_1_completed_at: datetime | None = None
    phase_2_completed_at: datetime | None = None
    phase_3_completed_at: datetime | None = None
    phase_4_completed_at: datetime | None = None
    phase_5_completed_at: datetime | None = None

    gate_approved_by: uuid.UUID | None = None
    gate_approved_by_name: str | None = None
    gate_approved_at: datetime | None = None
    gate_comments: str | None = None
    gate_history: list | None = None
    review_conditions: list[dict[str, Any]] = Field(default_factory=list)

    dfmea_id: uuid.UUID | None = None
    dfmea_document_no: str | None = None
    pfmea_id: uuid.UUID | None = None
    pfmea_document_no: str | None = None
    control_plan_id: uuid.UUID | None = None
    control_plan_document_no: str | None = None
    ppap_submission_id: uuid.UUID | None = None
    ppap_submission_part_no: str | None = None
    ppap_submission_part_name: str | None = None

    created_by: uuid.UUID
    created_by_name: str
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class APQPProjectListResponse(BaseModel):
    items: list[APQPProjectResponse]
    total: int
    page: int
    page_size: int


class APQPGateTransitionRequest(BaseModel):
    action: Literal["submit_gate", "approve_gate", "reject_gate", "cancel", "approve_gate_zero", "resolve_condition"]
    comments: str | None = Field(default=None, max_length=2000)
    decision: Literal["conditional"] | None = None
    review_conditions: list[dict[str, Any]] | None = Field(default=None, max_length=20)
    condition_id: uuid.UUID | None = None


class ReviewCondition(BaseModel):
    name: ShortText
    owner_id: uuid.UUID
    due_at: AwareDatetime
    allowed_work: list[ShortText] = Field(min_length=1, max_length=20)
    verification_evidence: Reason
    status: Literal["open"] = "open"
    blocking: bool = False


class APQPProjectStatsResponse(BaseModel):
    total_projects: int
    active_count: int
    pending_approval_count: int
    completed_count: int
    cancelled_count: int
    overdue_count: int
    phase_distribution: dict[int, int]
