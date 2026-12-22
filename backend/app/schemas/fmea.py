import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.fmea_limits import MAX_EDGES, MAX_NODES, MAX_TEXT, check_graph_limits
from app.schemas.characteristic import Characteristic

# DFMEA 专用节点类型（语义标识，字段与现有 Function 节点相同）
# SystemFunction = "SystemFunction"
# SubsystemFunction = "SubsystemFunction"
# ComponentFunction = "ComponentFunction"

RecommendedActionStatus = Literal["open", "in_progress", "completed", "not_executed"]


class RecommendationAdoption(BaseModel):
    field_id: str = Field(max_length=256)
    recommendation_id: str = Field(max_length=256)
    source: str = Field(max_length=128)
    stage_index: int
    adopted_text: str = Field(max_length=MAX_TEXT)


class GraphNodeSchema(BaseModel):
    id: str
    type: str
    name: str
    
    # 结构分析层级属性 (Step 2)
    process_number: str | None = None  # 仅用于 ProcessStep 的工序号，如 "OP30"
    classification: str | None = None  # 用于 ProcessWorkElement 的 4M 类型（Man/Machine/Material/Environment）或特性分类 (CC/SC)
    
    # 功能分析与要求属性 (Step 3)
    requirement: str | None = None     # 期望功能描述/技术要求
    specification: str | None = None   # 产品特性参数公差规格
    design_input: dict[str, str] | None = None
    work_element_id: str | None = None
    process_step_id: str | None = None
    # An explicit empty collection is a confirmed characteristic assessment.
    characteristics: list[Characteristic] | None = None

    # 风险分析属性 (Step 4 & 5)
    severity: int = Field(default=0, ge=0, le=10)            # 综合严重度 (1-10)
    severity_plant: int | None = Field(default=None, ge=0, le=10)     # 本厂影响严重度 (1-10)
    severity_customer: int | None = Field(default=None, ge=0, le=10)  # 直接客户/下级工厂影响严重度 (1-10)
    severity_user: int | None = Field(default=None, ge=0, le=10)      # 最终用户影响严重度 (1-10)
    
    occurrence: int = Field(default=0, ge=0, le=10)          # 频度 (1-10)
    detection: int = Field(default=0, ge=0, le=10)           # 探测度 (1-10)
    effect_assessments: dict[str, dict[str, str]] | None = None
    
    # 优化措施跟进属性 (Step 6)
    responsible: str | None = None      # 措施责任人
    due_date: str | None = None         # 计划完成日期
    status: str | None = None           # 措施状态 (如 open / closed / in_progress)
    action_taken: str | None = None     # 实际采取的措施描述
    completion_date: str | None = None  # 实际完成日期
    verification_evidence: str | None = None
    
    revised_severity: int = Field(default=0, ge=0, le=10)    # 改进后严重度 (1-10)
    revised_occurrence: int = Field(default=0, ge=0, le=10)  # 改进后频度 (1-10)
    revised_detection: int = Field(default=0, ge=0, le=10)   # 改进后探测度 (1-10)
    ap: str | None = None                                    # 初始措施优先级 (H / M / L)
    revised_ap: str | None = None                            # 改进后的措施优先级 (H / M / L)

    # Step 6 风险处置理由（挂 FailureCause；placeholder 行回退到 FailureMode）
    control_sufficiency_reason: str | None = None
    risk_acceptance_reason: str | None = None
    management_review_evidence: str | None = None
    # RecommendedAction canonical 状态（与 legacy `status` 并存，迁移期）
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
    scope: str | None = None
    purpose: str | None = None
    team: str | None = None
    timeframe: str | None = None
    tool: str | None = None
    task: str | None = None
    trend: str | None = None
    wizard_completed: bool | None = None  # Set True when wizard finishes; prevents editor redirect loop


class GraphDataSchema(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def validate_budget(cls, value):
        check_graph_limits(value)
        return value

    nodes: list[GraphNodeSchema] = Field(default_factory=list, max_length=MAX_NODES)
    edges: list[GraphEdgeSchema] = Field(default_factory=list, max_length=MAX_EDGES)
    wizardScope: WizardScopeSchema | None = None
    result: str | None = None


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
    adoptions: list[RecommendationAdoption] | None = Field(default=None, max_length=100)


class FMEAResponse(BaseModel):
    fmea_id: uuid.UUID
    document_no: str
    title: str
    fmea_type: str
    product_line_code: str
    factory_id: uuid.UUID | None = None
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
