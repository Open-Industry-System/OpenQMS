"""Allowlisted, read-only evidence. Integration payloads never cross this boundary."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field


class TraceFact(BaseModel):
    kind: Literal["purchase", "supplier", "inspection", "order", "defect", "drawing", "change"]
    source_id: UUID
    connection_id: UUID | None = None
    parent_id: UUID | None = None
    version: str
    updated_at: datetime | None
    fields: dict[str, str | int]


class TraceSync(BaseModel):
    system: Literal["ERP", "MES", "PLM"]
    data_type: str
    connection_id: UUID | None
    job_id: UUID | None
    completed_at: datetime | None
    state: Literal["current", "stale", "unverified", "unavailable"]


class TraceLesson(BaseModel):
    report_id: UUID
    document_no: str
    revision: str
    entry_id: UUID
    content_hash: str
    evidence_id: UUID
    symptom: str
    action: str
    verification: str


class TraceGroup(BaseModel):
    factory_id: UUID
    product_line_code: str
    material_code: str | None
    facts: list[TraceFact] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    sync: list[TraceSync] = Field(default_factory=list)
    lessons: list[TraceLesson] = Field(default_factory=list)


class ProductionTrace(BaseModel):
    lot_no: str
    product_line_code: str | None
    groups: list[TraceGroup]
