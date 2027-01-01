import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.production_trace import ProductionTrace
from app.schemas.search import QAResponse


class LotCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    receipt: str = Field(min_length=1, max_length=2048)
    report_id: uuid.UUID | None = None


class LotChoice(BaseModel):
    inspection_id: uuid.UUID
    label: str


class LotInvestigation(BaseModel):
    receipt: str
    lot_no: str
    inspection_id: uuid.UUID | None = None
    linked_report_id: uuid.UUID | None = None
    production: ProductionTrace | None = None
    choices: list[LotChoice] = Field(default_factory=list)
    unknown: list[str] = Field(default_factory=list)
    checks: list[str] = Field(default_factory=list)
    followups: list[str] = Field(default_factory=list)


class AssistantQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=500)
    lot_receipt: str | None = Field(default=None, min_length=1, max_length=2048)
    lot_choice: uuid.UUID | None = None
    report_id: uuid.UUID | None = None
    analysis_unavailable: bool = Field(default=False, strict=True)
    page: str | None = Field(default=None, pattern=r"^/[a-z0-9/-]{1,70}$")


class AssistantReply(QAResponse):
    actions: list[str] = Field(default_factory=list)
    investigation: LotInvestigation | None = None


class SessionCreate(BaseModel):
    scenario: str = Field(default="copilot", min_length=1, max_length=20)
    related_entity_type: str | None = Field(default=None, max_length=50)
    related_entity_id: uuid.UUID | None = None


class SessionOut(BaseModel):
    session_id: uuid.UUID
    scenario: str
    status: str
    created_at: datetime

    class Config:
        from_attributes = True


class MessageCreate(BaseModel):
    content: str = Field(min_length=1, max_length=500)


class MessageOut(BaseModel):
    assistant_text: str | None
    blocked: bool = False
    reason: str | None = None


class ActionOut(BaseModel):
    action_id: uuid.UUID
    tool_name: str
    status: str

    class Config:
        from_attributes = True


class DecisionIn(BaseModel):
    reason: str = ""
    new_payload: dict | None = None  # only for modify


class MaxScope(BaseModel):
    factory_ids: list[str] | None = None
    product_line_codes: list[str] | None = None
    model_config = ConfigDict(extra="forbid")


class WhitelistIn(BaseModel):
    tool_name: str
    action: str
    entity_type: str
    max_scope: MaxScope = Field(default_factory=MaxScope)
    required_permission: dict
    enabled: bool = True


class WhitelistOut(WhitelistIn):
    id: uuid.UUID

    class Config:
        from_attributes = True
