import uuid
from datetime import datetime
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.agent_d4_text import SourceDeclaration


from app.schemas.database_text import DatabaseTextInput

class AdoptRequest(DatabaseTextInput):
    capture_id: uuid.UUID | None = None
    d_step: Literal["d4", "d5"]
    adopted_text: str
    source: str
    stage_index: int | None = None
    item_ref: dict | None = None


class AdoptResponse(BaseModel):
    adoption_id: uuid.UUID
    d_step: str
    field_value: str


class VerificationCreate(DatabaseTextInput):
    model_config = ConfigDict(extra="forbid")
    root_cause_text: str
    method: Literal["measurement", "observation", "reproduction"] | None = None
    result: str | None = None
    conclusion: Literal["pending", "passed", "failed"] = "pending"
    evidence_attachments: list[dict] = []
    source_ref: dict | None = None
    source_declaration: SourceDeclaration | None = None

    @field_validator("root_cause_text")
    @classmethod
    def root_cause_text_must_be_non_empty(cls, v: str) -> str:
        # 防 D4 门禁被空验证记录绕过：gate 只数 is_verified=True 且绑定当前 d4_root_cause，
        # 根因文本必须非空白；strip 归一化后落库，与 gate 的 strip 比较一致
        if not v or not v.strip():
            raise ValueError("root_cause_text 不能为空")
        return v.strip()


class VerificationUpdate(DatabaseTextInput):
    model_config = ConfigDict(extra="forbid")
    method: Literal["measurement", "observation", "reproduction"] | None = None
    result: str | None = None
    conclusion: Literal["pending", "passed", "failed"] | None = None
    evidence_attachments: list[dict] | None = None
    source_ref: dict | None = None


class VerificationResponse(BaseModel):
    verification_id: uuid.UUID
    capa_id: uuid.UUID
    root_cause_text: str
    method: Literal["measurement", "observation", "reproduction"] | None
    result: str | None
    is_verified: bool  # 响应字段保留（列派生）
    conclusion: Literal["pending", "passed", "failed"]
    evidence_attachments: list[dict]
    source_ref: dict | None
    verified_by: uuid.UUID | None
    verified_at: datetime | None
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


class VerificationCreatedResponse(VerificationResponse):
    source_proof_issued: bool = False


class D7NodeActionCreate(DatabaseTextInput):
    action: Literal["confirmed", "skipped"]
    fmea_id: uuid.UUID | None = None  # 规则引擎兜底推荐无关联 FMEA
    failure_mode_node_id: str  # FMEA 节点 id 或合成 key（rule:<hash>）
    failure_cause_node_id: str | None = None
    match_source: str
    reason: str | None = None


class D7AutoFillRequest(DatabaseTextInput):
    fmea_id: uuid.UUID | None = None
    failure_mode_node_id: str
    failure_cause_node_id: str
    match_source: str


class D7AutoFillResponse(BaseModel):
    action_id: uuid.UUID
    prevention_control_node_id: str
    prevention_control_name_after: str
    is_new_control: bool


class D7NodeActionResponse(BaseModel):
    action_id: uuid.UUID
    capa_id: uuid.UUID
    action: str
    fmea_id: uuid.UUID | None
    failure_mode_node_id: str
    failure_cause_node_id: str | None
    match_source: str
    prevention_control_node_id: str | None
    prevention_control_name_before: str | None
    prevention_control_name_after: str | None
    reason: str | None
    acted_by: uuid.UUID
    acted_at: datetime
    status: str
    model_config = ConfigDict(from_attributes=True)


class VerificationOrigin(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['fmea']
    fmea_id: uuid.UUID
    cause_node_id: str
    factory_id: uuid.UUID
    product_line_code: str

class VerificationSourceResponse(VerificationResponse):
    known_source_origins: list[VerificationOrigin]

class VerificationCreatedSourceResponse(VerificationSourceResponse):
    source_proof_issued: bool = False


class D5SourceConfirmation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    verification_id: uuid.UUID
    token: str = Field(pattern=r'^[0-9a-f]{64}$')
    declares_complete_coverage: Literal[True]

    @field_validator('declares_complete_coverage', mode='before')
    @classmethod
    def explicit_declaration(cls, value):
        if value is not True:
            raise ValueError('Explicit source declaration required')
        return value


class D5SourceItem(BaseModel):
    verification_id: uuid.UUID
    token: str
    root_cause_text: str
    method: str
    result: str
    cause_node_id: str
    cause_label: str


class D5SourceReview(BaseModel):
    state: Literal['confirmable', 'missing_source', 'missing_verification', 'unavailable']
    items: list[D5SourceItem]
