"""Task input owns no execution identity or authorization scope."""
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from app.schemas.agent_d4_text import DerivedSourceScopeInput

ApprovalMode = Literal["auto", "manual", "full"]


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    report_id: UUID
    installation_id: UUID
    request_key: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=100)]
    initial_text: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=10000)]
    approval_mode: ApprovalMode = "manual"
    derived_source_scope: DerivedSourceScopeInput | None = None
    model_deployment_id: UUID | None = None


class BoundModelDeployment(BaseModel):
    profile: Literal['model_d4_candidate_v1','model_d5_proposal_v1','model_d5_proposal_r6_v1']
    deployment_id: UUID
    name: str
    version: str


class TaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True, protected_namespaces=())

    model_deployment: BoundModelDeployment | None = None
    task_id: UUID
    target_capa_id: UUID
    factory_id: UUID
    preferred_installation_id: UUID
    status: Literal["blocked_capability", "ready", "paused", "completed", "failed", "cancelled"]
    approval_mode: ApprovalMode
    created_at: datetime
    updated_at: datetime


class TaskList(BaseModel):
    items: list[TaskOut]
    total: int
    page: int
    page_size: int


class TaskMessageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=10000)]
    idempotency_key: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=100)]


class TaskMessageOut(BaseModel):
    """Restricted instruction content is returned only after initiator admission."""
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    message_id: UUID
    task_id: UUID
    sequence: int
    content: str
    sensitivity: Literal["restricted"]
    state: Literal["queued", "claimed", "accepted"]
    created_at: datetime


class TaskMessageAccepted(BaseModel):
    """Append acknowledgement never returns the restricted instruction content."""
    model_config = ConfigDict(from_attributes=True)

    message_id: UUID
    sequence: int
    state: Literal["queued", "claimed", "accepted"]


class SetApprovalMode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_mode: ApprovalMode


class DraftRequestCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    result_id: UUID
    recommendation_index: Annotated[int, Field(strict=True, ge=0, le=19)]
    idempotency_key: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=100)]


class DraftRequestDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["save", "cancel"]


class DraftRequestOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    request_id: UUID
    task_id: UUID
    result_id: UUID
    recommendation_index: int
    approval_mode: ApprovalMode
    status: Literal["pending", "saved", "cancelled"]
    proposed_text: str
    source_digest: str
    verification_id: UUID | None
    created_at: datetime


class DraftRequestList(BaseModel):
    approval_mode: ApprovalMode
    items: list[DraftRequestOut]
    total: int
    page: int
    page_size: int


class ResultShareCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recipient_id: UUID | None = None
    recipient_username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)] | None = None

    @model_validator(mode="after")
    def require_one_recipient(self):
        if (self.recipient_id is None) == (self.recipient_username is None):
            raise ValueError("Provide exactly one recipient")
        return self


class ResultShareOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    share_id: UUID
    result_id: UUID
    recipient_id: UUID
    created_at: datetime


class ResultShareList(BaseModel):
    items: list[ResultShareOut] = Field(max_length=50)


class PFMEADraftCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    result_id: UUID
    fmea_id: UUID
    proposed_title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    idempotency_key: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=100)]


class PFMEADraftOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    draft_id: UUID
    task_id: UUID
    result_id: UUID
    fmea_id: UUID
    status: Literal["pending", "draft", "cancelled"]
    approval_mode: ApprovalMode
    source_version: int
    source_lock_version: int
    source_digest: str
    old_title: str
    proposed_title: str
    created_at: datetime


class PFMEADraftList(BaseModel):
    items: list[PFMEADraftOut] = Field(max_length=50)


class SCARDraftSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    result_id: UUID
    supplier_id: UUID
    inspection_id: UUID


class SCARDraftBatch(SCARDraftSource):
    supplier_no: str
    inspection_no: str
    lot_no: str


class SCARDraftPreview(SCARDraftSource):
    description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    requested_action: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class SCARDraftCreate(SCARDraftPreview):
    idempotency_key: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=100)]


class SCARDraftOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    draft_id: UUID
    task_id: UUID
    result_id: UUID
    supplier_id: UUID
    inspection_id: UUID
    scar_id: UUID | None
    part_no: str
    lot_no: str
    status: Literal["pending", "saved", "cancelled"]
    approval_mode: ApprovalMode
    source_digest: str
    description: str
    requested_action: str
    created_at: datetime


class SCARDraftList(BaseModel):
    items: list[SCARDraftOut] = Field(max_length=50)
