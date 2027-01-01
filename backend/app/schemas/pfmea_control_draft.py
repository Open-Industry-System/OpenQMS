"""Employee-only PFMEA control revision. Graphs and CP rows are server-owned."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

NodeID = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=256)]
EmployeeText = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1,
                                                max_length=500, pattern=r"^[^\x00]+$")]


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result_id: UUID
    fmea_id: UUID


class Proposal(Source):
    version_id: UUID
    step_id: NodeID
    cause_id: NodeID
    control_id: NodeID
    proposed: EmployeeText
    reason: EmployeeText


class Confirmation(Proposal):
    expires_at: int = Field(strict=True, ge=1)
    preview_token: str = Field(pattern=r"^[a-f0-9]{64}$")
    confirm: Literal["save_revision"]


class ControlOut(BaseModel):
    step_id: str
    step: str
    mode: str
    cause_id: str
    cause: str
    control_id: str
    kind: Literal["PreventionControl", "DetectionControl"]
    name: str
    shared: bool
    detection_step_id: str | None
    detection_step: str | None


class Saved(Source):
    task_id: UUID
    version_id: UUID
    version: str
    document_no: str


class Choices(Source):
    task_id: UUID
    document_no: str
    title: str
    version_id: UUID
    version: str
    controls: list[ControlOut]
    saved: Saved | None = None


class Impact(BaseModel):
    cp_id: UUID
    document_no: str
    version: int
    item_id: UUID
    step_id: str
    step_no: str | None
    characteristic_no: str | None
    product_characteristic: str | None
    process_characteristic: str | None
    special_class: str | None
    control_method: str | None
    sample_frequency: str | None
    reaction_plan: str | None


class Preview(Proposal):
    task_id: UUID
    document_no: str
    version: str
    control: ControlOut
    impacts: list[Impact]
    evidence: list[str]
    expires_at: int
    preview_token: str
