"""Task-local investigation notes accept no caller-supplied content or verdict."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.schemas.agent_task import ApprovalMode


class InvestigationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result_id: UUID
    idempotency_key: UUID
    expected_mode: ApprovalMode


class InvestigationDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["save", "reject", "cancel"]


class InvestigationOut(BaseModel):
    draft_id: UUID
    task_id: UUID
    result_id: UUID
    approval_mode: ApprovalMode
    status: Literal["reviewing", "pending", "saved", "rejected", "cancelled"]
    review: Literal["manual", "direct", "reviewing", "clear", "allow", "deny", "human", "unavailable"]
    created_at: datetime
    document_no: str
    source_digest: str
    evidence: list[str]
    opposition: list[str]
    follow_up: list[str]
    receipts: list[UUID]
    references: list[str]


class InvestigationList(BaseModel):
    items: list[InvestigationOut]
    total: int
    page: int
    page_size: int
