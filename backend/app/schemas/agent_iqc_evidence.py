"""The employee can select reviewed versions, never provide evidence or a conclusion."""
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Version = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]


class EvidenceQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    report_id: UUID
    installation_id: UUID
    inspection_id: UUID | None = None


class EvidenceStart(EvidenceQuery):
    inspection_id: UUID
    request_key: UUID
    reviewed: list[Version] = Field(min_length=1, max_length=20)


class EvidenceOption(BaseModel):
    kind: Literal["IQC", "供应商", "PFMEA", "控制计划"]
    label: str
    version: Version


class InspectionOption(BaseModel):
    inspection_id: UUID
    sources: list[EvidenceOption]


class EvidenceOptions(BaseModel):
    items: list[InspectionOption]
