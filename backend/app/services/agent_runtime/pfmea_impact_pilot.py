"""Server-owned enrollment for a single PFMEA impact pilot installation."""
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.tenant_transaction import TenantBinding
from app.services.agent_runtime.model_egress import require_local_impact_recipient
from app.services.agent_runtime.pfmea_impact_tasks import R7_PLUGIN_KEY, R7_PROFILE
from app.services.agent_runtime.r5_executor import ApprovedRecipient
from app.services.agent_runtime.trial_policy import _unique_keys

_POLICY_FIELDS = {
    "schema_version", "profile", "tenant_id", "tenant_generation",
    "installation_id", "credential_epoch", "plugin_version", "expires_at", "model_recipients",
}


class ImpactReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    report_id: UUID
    fmea_ids: tuple[UUID, ...] = Field(max_length=32)


class ImpactAutomation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    actor_id: UUID
    deployment_id: UUID
    reports: tuple[ImpactReport, ...] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_scope(self):
        if len({r.report_id for r in self.reports}) != len(self.reports) or any(
            len(set(r.fmea_ids)) != len(r.fmea_ids) for r in self.reports
        ):
            raise ValueError("Duplicate impact scope")
        return self

    def targets(self, report_id):
        return next((r.fmea_ids for r in self.reports if r.report_id == report_id), None)


@dataclass(frozen=True, slots=True)
class ImpactPilot:
    tenant_id: UUID
    tenant_generation: int
    installation_id: UUID
    credential_epoch: int
    plugin_version: str
    expires_at: datetime
    model_recipients: tuple[ApprovedRecipient, ...] = field(repr=False)

    automation: ImpactAutomation | None = None

    def fingerprint(self) -> str:
        # Deployment HMACs pin each recipient. Live matching handles host
        # approval changes without invalidating unrelated deployments.
        pins = (
            3, R7_PROFILE, str(self.tenant_id), self.tenant_generation, str(self.installation_id),
            self.credential_epoch, self.plugin_version, self.expires_at.isoformat(),
        )
        return sha256(json.dumps(pins, separators=(",", ":")).encode()).hexdigest()

    def verify(self, binding: TenantBinding, installation):
        if (
            not isinstance(binding, TenantBinding) or binding.mode != "business"
            or (binding.tenant_id, binding.generation) != (self.tenant_id, self.tenant_generation)
            or (installation.installation_id, installation.credential_epoch, installation.plugin_version)
            != (self.installation_id, self.credential_epoch, self.plugin_version)
            or installation.plugin_key != R7_PLUGIN_KEY or not installation.enabled
            or self.expires_at <= datetime.now(UTC)
        ):
            raise PermissionError("Impact pilot unavailable")
        return self


def load_impact_pilot(
    path: str | None, *, enabled: bool, runtime_enabled: bool, tenant_mode: str,
) -> ImpactPilot | None:
    """Admit only a private policy in an explicitly enabled test tenant."""
    if not (enabled and runtime_enabled and tenant_mode == "dev" and path):
        return None
    from app.services.agent_runtime.local_d4_text_policy import _read_policy

    try:
        data = json.loads(_read_policy(path), object_pairs_hook=_unique_keys)
        automation = None
        if isinstance(data, dict) and "automation" in data:
            automation = ImpactAutomation.model_validate(data.pop("automation"))
        if (
            not isinstance(data, dict) or data.keys() != _POLICY_FIELDS
            or type(data["schema_version"]) is not int or data["schema_version"] != 3
            or data["profile"] != R7_PROFILE
            or any(type(data[key]) is not int or data[key] < 0
                   for key in ("tenant_generation", "credential_epoch"))
            or not isinstance(data["plugin_version"], str) or not 1 <= len(data["plugin_version"]) <= 40
        ):
            return None
        expiry = datetime.fromisoformat(data["expires_at"])
        if expiry.tzinfo is None or expiry <= datetime.now(UTC):
            return None
        raw_recipients = data["model_recipients"]
        if not isinstance(raw_recipients, list) or not 1 <= len(raw_recipients) <= 100:
            return None
        recipients = tuple(ApprovedRecipient.model_validate(item) for item in raw_recipients)
        if len(set(recipients)) != len(recipients):
            return None
        for recipient in recipients:
            require_local_impact_recipient(recipient.kind, recipient.allowed_addresses)
        return ImpactPilot(
            UUID(data["tenant_id"]), data["tenant_generation"], UUID(data["installation_id"]),
            data["credential_epoch"], data["plugin_version"], expiry, recipients, automation,
        )
    except (OSError, ValueError, TypeError, AttributeError):
        return None
