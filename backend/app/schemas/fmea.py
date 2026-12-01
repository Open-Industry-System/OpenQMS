import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.schemas.characteristic import Characteristic

# DFMEA specific node type (semantic marker, same fields as the existing Function node)
# SystemFunction = "SystemFunction"
# SubsystemFunction = "SubsystemFunction"
# ComponentFunction = "ComponentFunction"

RecommendedActionStatus = Literal["open", "in_progress", "completed", "not_executed"]


class RecommendationAdoption(BaseModel):
    field_id: str
    recommendation_id: str
    source: str
    stage_index: int
    adopted_text: str


class GraphNodeSchema(BaseModel):
    id: str
    type: str
    name: str
    
    # structure analysis level attributes (Step 2)
    process_number: str | None = None  # only for the process step number of a ProcessStep, e.g. "OP30"
    classification: str | None = None  # 4M type (Man/Machine/Material/Environment) or characteristic class of a ProcessWorkElement (CC/SC)
    
    # function analysis and requirement attributes (Step 3)
    requirement: str | None = None     # expected function description/technical requirement
    specification: str | None = None   # product characteristic parameter tolerance specification
    # New structured characteristics. None means this legacy node has no collection;
    # an explicit [] is retained as a confirmed empty collection.
    characteristics: list[Characteristic] | None = None

    # risk analysis attributes (Step 4 & 5)
    severity: int = Field(default=0, ge=0, le=10)            # overall severity (1-10)
    severity_plant: int | None = Field(default=None, ge=0, le=10)     # severity of the effect on the own plant (1-10)
    severity_customer: int | None = Field(default=None, ge=0, le=10)  # severity of the effect on the direct customer/downstream plant (1-10)
    severity_user: int | None = Field(default=None, ge=0, le=10)      # severity of the effect on the end user (1-10)
    
    occurrence: int = Field(default=0, ge=0, le=10)          # occurrence (1-10)
    detection: int = Field(default=0, ge=0, le=10)           # detection (1-10)
    
    # optimization action follow-up attributes (Step 6)
    responsible: str | None = None      # action owner
    due_date: str | None = None         # planned completion date
    status: str | None = None           # action status (e.g. open / closed / in_progress)
    action_taken: str | None = None     # description of the action actually taken
    completion_date: str | None = None  # actual completion date
    
    revised_severity: int = Field(default=0, ge=0, le=10)    # revised severity (1-10)
    revised_occurrence: int = Field(default=0, ge=0, le=10)  # revised occurrence (1-10)
    revised_detection: int = Field(default=0, ge=0, le=10)   # revised detection (1-10)
    ap: str | None = None                                    # initial action priority (H / M / L)
    revised_ap: str | None = None                            # revised action priority (H / M / L)

    # Step 6 risk treatment justification (on the FailureCause; placeholder rows fall back to the FailureMode)
    control_sufficiency_reason: str | None = None
    risk_acceptance_reason: str | None = None
    management_review_evidence: str | None = None
    # RecommendedAction canonical status (coexists with legacy `status` during the migration period)
    recommended_action_status: RecommendedActionStatus | None = None

    @field_validator("ap")
    @classmethod
    def validate_ap(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if v not in ("H", "M", "L", ""):
            raise ValueError('ap must be one of "H", "M", "L", or empty')
        return v

    @field_validator("revised_ap")
    @classmethod
    def validate_revised_ap(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if v not in ("H", "M", "L", ""):
            raise ValueError('revised_ap must be one of "H", "M", "L", or empty')
        return v


class GraphEdgeSchema(BaseModel):
    source: str
    target: str
    type: str


class WizardScopeSchema(BaseModel):
    team: str | None = None
    timeframe: str | None = None
    tool: str | None = None
    task: str | None = None
    trend: str | None = None
    wizard_completed: bool | None = None  # Set True when wizard finishes; prevents editor redirect loop


class GraphDataSchema(BaseModel):
    nodes: list[GraphNodeSchema] = []
    edges: list[GraphEdgeSchema] = []
    wizardScope: WizardScopeSchema | None = None


class FMEACreate(BaseModel):
    title: str
    document_no: str
    fmea_type: str = "PFMEA"
    product_line_code: str = "DC-DC-100"


class FMEAUpdate(BaseModel):
    title: str | None = None
    graph_data: GraphDataSchema | None = None
    product_line_code: str | None = None
    lock_version: int | None = None
    confirmed_latest_lock_version: int | None = None
    adoptions: list[RecommendationAdoption] | None = None


class FMEAResponse(BaseModel):
    fmea_id: uuid.UUID
    document_no: str
    title: str
    fmea_type: str
    product_line_code: str
    status: str
    version: int
    lock_version: int = 0
    graph_data: dict
    created_by: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime
    approved_by: uuid.UUID | None = None
    approved_at: datetime | None = None

    model_config = {"from_attributes": True}


class FMEAListResponse(BaseModel):
    items: list[FMEAResponse]
    total: int
    page: int
    page_size: int


class TransitionRequest(BaseModel):
    target_status: str
    reason: str | None = None
