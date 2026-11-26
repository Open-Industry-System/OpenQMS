import uuid
from datetime import datetime
from typing import Literal
from pydantic import BaseModel, ConfigDict, field_validator

from app.schemas.agent_d4_text import SourceDeclaration


class AdoptRequest(BaseModel):
    d_step: Literal["d4", "d5"]
    adopted_text: str
    source: str
    stage_index: int | None = None
    item_ref: dict | None = None


class AdoptResponse(BaseModel):
    adoption_id: uuid.UUID
    d_step: str
    field_value: str


class VerificationCreate(BaseModel):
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
        # prevents the D4 gate from being bypassed by empty verification records: the gate only counts is_verified=True bound to the current d4_root_cause,
        # the root cause text must be non-blank; stored after strip normalization, consistent with the gate's strip comparison
        if not v or not v.strip():
            raise ValueError("root_cause_text must not be empty")
        return v.strip()


class VerificationUpdate(BaseModel):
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
    is_verified: bool  # response field kept (derived from columns)
    conclusion: Literal["pending", "passed", "failed"]
    evidence_attachments: list[dict]
    source_ref: dict | None
    verified_by: uuid.UUID | None
    verified_at: datetime | None
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


class VerificationCreatedResponse(VerificationResponse):
    source_proof_issued: bool = False


class D7NodeActionCreate(BaseModel):
    action: Literal["confirmed", "skipped"]
    fmea_id: uuid.UUID | None = None  # rule-engine fallback recommendations have no linked FMEA
    failure_mode_node_id: str  # FMEA node id or synthetic key (rule:<hash>)
    failure_cause_node_id: str | None = None
    match_source: str
    reason: str | None = None


class D7AutoFillRequest(BaseModel):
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
