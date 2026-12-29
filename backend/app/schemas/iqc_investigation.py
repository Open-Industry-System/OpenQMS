"""Short-lived employee review of formal incoming inspection evidence."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

InvestigationStep = Literal["check_existing", "review_existing", "complete_evidence", "verify_reinspection"]
InvestigationGap = Literal["part", "lot", "observed_date", "observation", "reinspection", "amendment"]


class InvestigationRecord(BaseModel):
    number: str
    outcome: str
    is_reinspection: bool


class InvestigationLink(BaseModel):
    number: str
    href: str


class InvestigationFacts(BaseModel):
    part: str | None
    lot: str | None
    inspection_date: str | None
    observation: str | None
    concession_recorded: bool


class InvestigationPreview(BaseModel):
    version: str
    facts: InvestigationFacts
    records: list[InvestigationRecord]
    investigations: list[InvestigationLink]
    gaps: list[InvestigationGap]
    next_step: InvestigationStep
    d2_draft: str | None


class InvestigationConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str = Field(pattern=r"^[a-f0-9]{64}$")


class ConfirmedInvestigationDraft(BaseModel):
    d2_draft: str
