"""Read platform-owned executor approvals and select within the current tenant."""

from datetime import UTC, datetime
import json

from app.core.tenant_transaction import TenantBinding
from app.services.agent_runtime.local_d4_text_policy import _read_policy
from app.services.agent_runtime.r5_executor import ControlledPilot
from app.services.agent_runtime.trial_policy import _unique_keys


def load_controlled_policies(path, *, enabled, runtime_enabled, tenant_mode):
    if not (path and enabled and runtime_enabled and tenant_mode == 'dev'):
        return None
    from app.services.agent_runtime.r5_executor import parse_controlled_pilot

    try:
        data = json.loads(_read_policy(path), object_pairs_hook=_unique_keys)
        if not isinstance(data, dict):
            return None
        if data.get('schema_version') != 4:
            return parse_controlled_pilot(data)
        if set(data) != {'schema_version', 'entries'} or type(data['schema_version']) is not int:
            return None
        entries = data['entries']
        if not isinstance(entries, list) or len(entries) != 2:
            return None
        pilots = tuple(parse_controlled_pilot(entry) for entry in entries)
        if (any(pilot is None for pilot in pilots)
                or {pilot.profile for pilot in pilots} != {'model_d4_candidate_v1', 'model_d5_proposal_r6_v1'}
                or len({pilot.installation_id for pilot in pilots}) != 2
                or len({(pilot.tenant_id, pilot.tenant_generation, pilot.platform_port,
                         pilot.expires_at) for pilot in pilots}) != 1):
            return None
        return pilots
    except (OSError, ValueError, TypeError, KeyError, PermissionError):
        return None


def select_controlled_pilot(db, *, installation_id=None, policy_sha256=None):
    binding = db.info.get('tenant_binding')
    if not isinstance(binding, TenantBinding) or binding.mode != 'business':
        return None
    current = db.info.get('r5_controlled_pilot')
    entries = current if isinstance(current, tuple) else (current,)
    now = datetime.now(UTC)
    matches = [
        pilot for pilot in entries
        if isinstance(pilot, ControlledPilot)
        and pilot.tenant_id == binding.tenant_id
        and pilot.tenant_generation == binding.generation
        and pilot.expires_at > now
        and (installation_id is None or pilot.installation_id == installation_id)
        and (policy_sha256 is None or pilot.fingerprint() == policy_sha256)
    ]
    return matches[0] if len(matches) == 1 else None
