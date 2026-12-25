import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator

from app.services.ppap_urls import safe_evidence_url


class PPAPPackageIdentity(BaseModel):
    submission_direction: Literal["outbound", "inbound"] | None = None
    drawing_revision: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] | None = None
    trial_batch_no: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] | None = None
    customer_requirement_version: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] | None = None


class MaterialRequirement(BaseModel):
    material: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    disposition: Literal["submit", "retain", "not_applicable"]


class PPAPManufacturingIdentity(BaseModel):
    manufacturing_site: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)] | None = None
    manufacturing_scope: dict[str, Any] | None = None
    submission_reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)] | None = None


class PPAPCreate(PPAPPackageIdentity, PPAPManufacturingIdentity):
    supplier_id: uuid.UUID
    part_no: str
    part_name: str
    submission_level: int = Field(ge=1, le=5, default=3)
    submission_date: date | None = None
    customer_name: str | None = None
    product_line_code: str | None = None
    notes: str | None = None
    customer_material_requirements: list[MaterialRequirement] | None = Field(default=None, max_length=19)


class PPAPUpdate(PPAPPackageIdentity, PPAPManufacturingIdentity):
    part_no: str | None = None
    part_name: str | None = None
    submission_level: int | None = Field(ge=1, le=5, default=None)
    customer_name: str | None = None
    product_line_code: str | None = None
    notes: str | None = None
    customer_material_requirements: list[MaterialRequirement] | None = Field(default=None, max_length=19)


class PPAPElementUpdate(BaseModel):
    status: Literal["pending", "in_review", "approved", "not_applicable"] | None = None
    notes: str | None = None
    file_url: str | None = None
    disposition: Literal["submit", "retain", "not_applicable"] | None = None
    source_version: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None = None
    evidence: dict[str, Any] | None = None
    customer_waiver: dict[str, Any] | None = None


class PPAPElementResponse(BaseModel):
    element_id: uuid.UUID
    submission_id: uuid.UUID
    element_no: int
    element_name: str
    required: bool
    status: str
    reviewed_by: uuid.UUID | None
    reviewed_at: datetime | None
    file_url: str | None
    notes: str | None
    sort_order: int
    disposition: str | None
    source_version: str | None
    evidence_filename: str | None
    evidence_revision: int | None
    evidence: dict[str, Any] | None = None
    customer_waiver: dict[str, Any] | None = None

    @field_validator("file_url")
    @classmethod
    def hide_unsafe_link(cls, value: str | None) -> str | None:
        return safe_evidence_url(value)

    @field_validator("evidence", "customer_waiver")
    @classmethod
    def hide_unsafe_reference(cls, value: dict | None) -> dict | None:
        if value and "file_url" in value:
            return value | {"file_url": safe_evidence_url(value["file_url"])}
        return value

    model_config = {"from_attributes": True}


class PPAPResponse(PPAPPackageIdentity, PPAPManufacturingIdentity):
    submission_id: uuid.UUID
    ppap_no: str
    supplier_id: uuid.UUID
    factory_id: uuid.UUID
    supplier_name: str | None = None
    supplier_no: str | None = None
    part_no: str
    part_name: str
    submission_level: int
    submission_date: date | None
    customer_name: str | None
    product_line_code: str | None
    status: str
    revision: int
    rejection_reason: str | None
    approved_by: uuid.UUID | None
    approved_at: datetime | None
    notes: str | None
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime
    elements: list[PPAPElementResponse]
    customer_decision: dict[str, Any] | None = None
    customer_submission: dict[str, Any] | None = None
    revision_history: list[dict[str, Any]] = Field(default_factory=list)

    model_config = {"from_attributes": True}


class PPAPListResponse(BaseModel):
    items: list[PPAPResponse]
    total: int
    page: int
    page_size: int


class PPAPTransitionRequest(BaseModel):
    action: Literal["submit", "approve", "reject", "resubmit", "register_customer_submission", "register_customer_decision"]
    rejection_reason: str | None = None
    customer_decision: dict[str, Any] | None = None
