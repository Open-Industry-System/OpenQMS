import uuid
from urllib.parse import urlsplit
from datetime import date, datetime
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

AlertEvidenceText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]

# ─── Alerts ────────────────────────────────────────────────────────────────────

class AlertListParams(BaseModel):
    page: int = 1
    page_size: int = 20
    risk_level: Optional[str] = None
    status: Optional[str] = None
    supplier_id: Optional[uuid.UUID] = None
    product_line_code: Optional[str] = None


class AlertResponse(BaseModel):
    alert_id: uuid.UUID
    supplier_id: uuid.UUID
    supplier_name: str = ""
    supplier_no: str = ""
    risk_level: str
    risk_score: float
    quality_score: float
    delivery_score: float
    compliance_score: float
    rule_results: list[dict]
    alert_type: str
    status: str
    handled_by: Optional[uuid.UUID]
    handled_at: Optional[datetime]
    handle_note: Optional[str]
    linked_scar_id: Optional[uuid.UUID]
    linked_capa_id: Optional[uuid.UUID]
    snapshot_date: date
    product_line_code: Optional[str]
    created_at: datetime
    updated_at: datetime
    supply_scope: dict | None = None
    sources: list[dict] = Field(default_factory=list)
    closure_evidence: dict | None = None
    previous_assessments: list[dict] = Field(default_factory=list)
    notification_deliveries: list[dict] = Field(default_factory=list)
    prior_alert_id: uuid.UUID | None = None
    rule_version: str | None = None
    review_required: bool = False

    model_config = ConfigDict(from_attributes=True)

    @classmethod
    def from_alert(cls, alert):
        projected = cls.model_validate(alert)
        return cls.model_validate(projected.model_dump() | {
            key: value for key, value in (alert.workflow_data or {}).items()
            if key in {"supply_scope", "sources", "closure_evidence", "previous_assessments",
                       "notification_deliveries", "prior_alert_id", "rule_version", "review_required"}
        })


class AlertListResponse(BaseModel):
    items: list[AlertResponse]
    total: int
    page: int
    page_size: int


class AlertClosureEvidence(BaseModel):
    containment: AlertEvidenceText
    affected_lots: list[AlertEvidenceText] = Field(min_length=1, max_length=50)
    verification: AlertEvidenceText
    follow_up: AlertEvidenceText


class HandleAlertRequest(BaseModel):
    action: Literal["acknowledge", "ignore", "submit_review", "close"]
    note: Optional[AlertEvidenceText] = None
    closure_evidence: AlertClosureEvidence | None = None
    containment: AlertEvidenceText | None = None
    affected_lots: list[AlertEvidenceText] | None = None
    verification: AlertEvidenceText | None = None
    follow_up: AlertEvidenceText | None = None
    exclusion_sources: list[AlertEvidenceText] | None = Field(default=None, max_length=50)

    @model_validator(mode="after")
    def collect_review_fields(self):
        if not self.closure_evidence and self.action == "submit_review":
            self.closure_evidence = AlertClosureEvidence.model_validate({
                key: getattr(self, key) for key in AlertClosureEvidence.model_fields
            })
        return self


# ─── Dashboard ─────────────────────────────────────────────────────────────────

class RiskDashboardResponse(BaseModel):
    high_risk_count: int
    critical_risk_count: int
    open_alert_count: int
    avg_risk_score: float
    risk_distribution: dict  # {"low": N, "medium": N, "high": N, "critical": N}
    supplier_risk_points: list[dict]  # For scatter plot


# ─── Configs ───────────────────────────────────────────────────────────────────

class RuleConfigResponse(BaseModel):
    config_id: uuid.UUID
    rule_id: str
    enabled: bool
    thresholds: dict
    weight: float
    supplier_id: Optional[uuid.UUID]
    category: str
    product_line_code: Optional[str]
    updated_by: uuid.UUID
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class RuleConfigUpdateRequest(BaseModel):
    enabled: Optional[bool] = None
    thresholds: Optional[dict] = None
    weight: Optional[float] = None
    effective_from: date | None = None
    reason: str | None = Field(default=None, max_length=500)


# ─── Notification Channels ─────────────────────────────────────────────────────

class WebhookConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    url: str = Field(min_length=1, max_length=4096)
    secret: str | None = Field(default=None, max_length=2048)
    bearer_token: str | None = Field(default=None, max_length=4096, pattern=r"^[!-~]+$")
    basic_username: str | None = Field(default=None, max_length=256, pattern=r"^[^:\r\n]+$")
    basic_password: str | None = Field(default=None, min_length=1, max_length=2048)

    @model_validator(mode="after")
    def check_destination(self):
        url = self.url
        parts = urlsplit(url)
        if (not url.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in url)
                or "\\" in url or "#" in url or "@" in parts.netloc or "%" in parts.netloc
                or parts.scheme != "https" or not parts.hostname or parts.port == 0):
            raise ValueError("Invalid HTTPS webhook destination")
        if bool(self.basic_username) != bool(self.basic_password) or (self.basic_username and self.bearer_token):
            raise ValueError("Invalid webhook authentication")
        return self


class ChannelCreateRequest(BaseModel):
    channel_type: Literal["email", "webhook"]
    config: dict
    min_risk_level: str = "high"
    enabled: bool = True
    supplier_id: Optional[uuid.UUID] = None
    product_line_code: Optional[str] = None


class ChannelUpdateRequest(BaseModel):
    config: Optional[dict] = None
    min_risk_level: Optional[str] = None
    enabled: Optional[bool] = None


class ChannelResponse(BaseModel):
    channel_id: uuid.UUID
    channel_type: str
    config: dict
    min_risk_level: str
    enabled: bool
    supplier_id: Optional[uuid.UUID]
    product_line_code: Optional[str]
    created_by: uuid.UUID
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# ─── Evaluation ────────────────────────────────────────────────────────────────

class EvaluationResponse(BaseModel):
    supplier_id: uuid.UUID
    risk_level: str
    risk_score: float
    quality_score: float
    delivery_score: float
    compliance_score: float
    rule_results: list[dict]
    alert_id: Optional[uuid.UUID] = None
    supply_scope: dict | None = None
    evaluation_status: str = "available"
    assessment_status: str = "complete"
    unassigned_receipt_count: int = 0
    disruption_events: list[dict] = Field(default_factory=list)
    rule_version: str | None = None
