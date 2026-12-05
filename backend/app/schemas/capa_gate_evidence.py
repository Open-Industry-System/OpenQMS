import uuid
from datetime import date
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, Field, FiniteFloat, StringConstraints


EvidenceText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class CorrectiveAction(BaseModel):
    verification_id: uuid.UUID
    description: EvidenceText
    owner_id: uuid.UUID
    planned_date: date
    process_step: EvidenceText
    verification_method: EvidenceText


class EffectivenessCriteria(BaseModel):
    minimum_lots: int = Field(gt=0)
    minimum_sample_per_lot: int = Field(gt=0)
    max_nonconforming_per_lot: int = Field(ge=0)
    spec_revision: EvidenceText
    process_step: EvidenceText
    part_no: EvidenceText
    diameter_lower_mm: FiniteFloat
    diameter_upper_mm: FiniteFloat


class EffectivenessLot(BaseModel):
    lot_no: EvidenceText
    sample_qty: int = Field(ge=0)
    nonconforming_qty: int = Field(ge=0)
    measured_at: AwareDatetime
    spec_revision: EvidenceText
    process_step: EvidenceText
    part_no: EvidenceText
    first_article_diameter_mm: FiniteFloat | None = None
    reference: EvidenceText


class EffectivenessVerification(BaseModel):
    implemented_at: AwareDatetime
    implementation_references: list[EvidenceText] = Field(min_length=1, max_length=100)
    criteria: EffectivenessCriteria
    lots: list[EffectivenessLot] = Field(max_length=500)


class ContainmentRelease(BaseModel):
    verification_id: uuid.UUID
    product_line_code: str
    lots: list[EvidenceText] = Field(min_length=1, max_length=500)
    effective_at: AwareDatetime
    execution_reference: EvidenceText


class RecurrenceCreate(BaseModel):
    source_ref: EvidenceText
    lot_no: EvidenceText
    description: EvidenceText


class ReopenRequest(BaseModel):
    reason: EvidenceText
    invalidated_evidence: list[EvidenceText] = Field(min_length=1, max_length=100)
