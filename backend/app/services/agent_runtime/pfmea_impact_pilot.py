"""Server-owned enrollment for a single PFMEA impact pilot installation."""
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
import json
from uuid import UUID

from app.core.tenant_transaction import TenantBinding
from app.services.agent_runtime.pfmea_impact_tasks import R7_PLUGIN_KEY, R7_PROFILE
from app.services.agent_runtime.trial_policy import _unique_keys

_POLICY_FIELDS = {
    "schema_version", "profile", "tenant_id", "tenant_generation",
    "installation_id", "credential_epoch", "plugin_version", "expires_at",
}


@dataclass(frozen=True, slots=True)
class ImpactPilot:
    tenant_id: UUID
    tenant_generation: int
    installation_id: UUID
    credential_epoch: int
    plugin_version: str
    expires_at: datetime

    def fingerprint(self) -> str:
        pins = (
            2, R7_PROFILE, str(self.tenant_id), self.tenant_generation, str(self.installation_id),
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
        if (
            not isinstance(data, dict) or data.keys() != _POLICY_FIELDS
            or type(data["schema_version"]) is not int or data["schema_version"] != 2
            or data["profile"] != R7_PROFILE
            or any(type(data[key]) is not int or data[key] < 0
                   for key in ("tenant_generation", "credential_epoch"))
            or not isinstance(data["plugin_version"], str) or not 1 <= len(data["plugin_version"]) <= 40
        ):
            return None
        expiry = datetime.fromisoformat(data["expires_at"])
        if expiry.tzinfo is None or expiry <= datetime.now(UTC):
            return None
        return ImpactPilot(
            UUID(data["tenant_id"]), data["tenant_generation"], UUID(data["installation_id"]),
            data["credential_epoch"], data["plugin_version"], expiry,
        )
    except (OSError, ValueError, TypeError, AttributeError):
        return None
