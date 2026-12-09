"""Private lease identity for the shared preview's controlled source declaration."""

from datetime import UTC, datetime
import os
import re
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select

from app.core.tenant_transaction import TenantBinding
from app.models.agent_derived_source import AgentPluginDerivedSourceScope
from app.models.agent_plugin import AgentPluginGrant, AgentPluginInstallation
from app.services.agent_runtime.model_egress import D4_PROFILE, R5_PLUGIN_KEY, R6_PROFILE
from app.services.agent_runtime.r5_executor import ControlledPilot
from app.services.capa_agent_capabilities import CAPA_D4_ROOT_CAUSE_TEXT_CONTRACT, D4_FMEA_INPUT_CONTRACT

CAUSE = 'cause-a'


def fixture_id(slug, record):
    return uuid5(NAMESPACE_URL, f'openqms.test/r6/{slug}/{record}')


def lease_pilots(db, report, source_ref):
    lease = os.environ.get('OPENQMS_R6_ACCEPTANCE_LEASE', '')
    if not re.fullmatch('[0-9a-f]{32}', lease):
        return None
    slug = 'r6-' + lease
    binding = db.info.get('tenant_binding')
    pilots = db.info.get('r5_controlled_pilot')
    if (not isinstance(binding, TenantBinding) or binding.mode != 'business'
            or binding.schema_name != 'tenant_' + slug.replace('-', '_')
            or report.report_id != fixture_id(slug, '8d')
            or report.fmea_ref_id != fixture_id(slug, 'fmea')
            or source_ref != {'fmea_id': str(report.fmea_ref_id), 'cause_node_id': CAUSE}
            or not isinstance(pilots, tuple) or len(pilots) != 2):
        return None
    now = datetime.now(UTC)
    if any(not isinstance(pilot, ControlledPilot)
           or pilot.tenant_id != binding.tenant_id or pilot.tenant_generation != binding.generation
           or pilot.approval.linux_runner_sha256 is None or pilot.expires_at <= now for pilot in pilots):
        return None
    if (len({pilot.installation_id for pilot in pilots}) != 2
            or len({pilot.expires_at for pilot in pilots}) != 1
            or {pilot.profile for pilot in pilots} != {D4_PROFILE, R6_PROFILE}):
        return None
    return pilots


async def source_declaration_deadline(db, report, source_ref):
    pilots = lease_pilots(db, report, source_ref)
    if pilots is None:
        return None
    # Administrative grant changes take the installation lock first. Hold both
    # locks through the employee verification transaction and preserve that order.
    with db.no_autoflush:
        installations = {plugin.installation_id: plugin for plugin in await db.scalars(
            select(AgentPluginInstallation).where(AgentPluginInstallation.installation_id.in_(
                [pilot.installation_id for pilot in pilots]), AgentPluginInstallation.enabled.is_(True),
                AgentPluginInstallation.plugin_key == R5_PLUGIN_KEY)
            .order_by(AgentPluginInstallation.installation_id).with_for_update()
            .execution_options(populate_existing=True))}
    if len(installations) != 2:
        return None
    contracts = {D4_PROFILE: D4_FMEA_INPUT_CONTRACT, R6_PROFILE: CAPA_D4_ROOT_CAUSE_TEXT_CONTRACT}
    now = datetime.now(UTC)
    for pilot in pilots:
        try:
            pilot.verify(db.info['tenant_binding'], installations[pilot.installation_id])
        except (OSError, PermissionError, ValueError):
            return None
        contract = contracts[pilot.profile]
        with db.no_autoflush:
            grants = list(await db.scalars(select(AgentPluginGrant).join(
                AgentPluginDerivedSourceScope,
                AgentPluginDerivedSourceScope.plugin_grant_id == AgentPluginGrant.grant_id).where(
                AgentPluginGrant.installation_id == pilot.installation_id,
                AgentPluginGrant.capability_id == contract.capability_id, AgentPluginGrant.enabled.is_(True),
                AgentPluginGrant.expires_at > now, AgentPluginGrant.expires_at == pilot.expires_at,
                AgentPluginDerivedSourceScope.target_report_id == report.report_id,
                AgentPluginDerivedSourceScope.derived_projection_id == contract.capability_id,
                AgentPluginDerivedSourceScope.source_module == 'fmea',
                AgentPluginDerivedSourceScope.source_projection_id == contract.source_projection_id,
                AgentPluginDerivedSourceScope.fmea_id == report.fmea_ref_id,
                AgentPluginDerivedSourceScope.cause_node_id == CAUSE,
            ).execution_options(populate_existing=True)))
        if not any(grant.object_ids == [str(report.report_id)] and grant.factory_ids == [str(report.factory_id)]
                   and grant.product_line_codes == [report.product_line_code] for grant in grants):
            return None
    if lease_pilots(db, report, source_ref) != pilots:
        return None
    return pilots[0].expires_at
