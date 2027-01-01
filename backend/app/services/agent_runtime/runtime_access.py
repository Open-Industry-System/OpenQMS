"""Current server authority for each runtime operation and final delivery boundary."""
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import Module
from app.core.deps import RequestScope
from app.core.factory_scope import FactoryScope, ProductLineScope
from app.core.tenant_transaction import TenantBinding
from app.models.agent_plugin import AgentPluginGrant, AgentPluginInstallation
from app.models.agent_task import AgentRun, AgentTask, AgentTaskGrant
from app.models.agent_d4_recovery import D4TaskParentGrant
from app.models.agent_derived_source import AgentPluginDerivedSourceScope, AgentTaskDerivedSourceScope
from app.models.user import User
from app.schemas.agent_plugin import PluginManifest
from app.schemas.agent_runtime import RuntimeCapabilities, RuntimeCapability
from app.services.agent.permissions.access import authorize
from app.services.agent.permissions.catalog import EVIDENCE_MODULES, get_capability
from app.services.agent.permissions.delivery import DeliveryAttempt, can_deliver
from app.services.agent.permissions.types import AccessAttempt, ApprovalFloor, Grant
from app.services.agent_runtime import control_authority_fence as fence
from app.services.agent_runtime import evidence_readers, run_auth, task_service
from app.services.capa_agent_capabilities import D4_FMEA_INPUT_CONTRACT
from app.services.agent_runtime.trial_policy import TrialAdmission
from app.services.agent_runtime.deployment_profiles import METADATA_PROFILE, PROFILES, TEXT_CAPABILITY
from app.services.agent_runtime.derived_source_grants import current_source_for_target, scope_from_row

# Only deployment-owned policy can permit egress. Neither headers nor plugin
# manifests can add a tuple. Production remains empty and canonical CAPA DENY.
TRUSTED_DELIVERY_DEPLOYMENTS: frozenset[tuple[str, UUID, str]] = frozenset()


@dataclass(frozen=True)
class TaskAuthority:
    scope: RequestScope
    capabilities: tuple[RuntimeCapability, ...]
    target_product_line_code: str
    trial: TrialAdmission | None
    current_source: object | None = None
    source_grant_pairs: tuple = ()
    basis_available: bool = True
    evidence_objects: dict[str, frozenset[UUID]] = field(default_factory=dict)


@dataclass(frozen=True)
class RuntimeIdentity:
    task: AgentTask
    run: AgentRun
    installation: AgentPluginInstallation
    binding: TenantBinding | None
    scope: RequestScope
    capabilities: tuple[RuntimeCapability, ...]
    target_product_line_code: str
    _token: str = field(repr=False)
    trial: TrialAdmission | None = None
    evidence_objects: dict[str, frozenset[UUID]] = field(default_factory=dict)


def _grant(row) -> Grant | None:
    try:
        return Grant(row.capability_id, frozenset(UUID(value) for value in row.factory_ids),
            None if row.object_ids is None else frozenset(UUID(value) for value in row.object_ids),
            None if row.product_line_codes is None else frozenset(row.product_line_codes), row.expires_at)
    except (ValueError, TypeError, AttributeError):
        return None


async def authorize_task(db: AsyncSession, task: AgentTask,
                         installation: AgentPluginInstallation) -> TaskAuthority:
    """Fresh scalar identity/grants at the pinned target; shared by claim/verify."""
    if await task_service.is_impact_task(db, task.task_id):
        raise PermissionError(run_auth.INVALID_TOKEN)
    with db.no_autoflush:
        user = await db.scalar(select(User).where(User.user_id == task.executor_user_id)
            .execution_options(populate_existing=True))
    if user is None:
        raise PermissionError(run_auth.INVALID_TOKEN)
    placeholder = RequestScope(FactoryScope([], None), None, ProductLineScope("NONE", []), user)
    levels, factories, lines = await task_service._current_access(db, placeholder)
    try:
        target = await task_service._target(db, task.target_capa_id, factories, lines)
    except LookupError:
        raise PermissionError(run_auth.INVALID_TOKEN) from None
    if task.factory_id != target.factory_id:
        raise PermissionError(run_auth.INVALID_TOKEN)
    try:
        manifest = PluginManifest.model_validate(installation.manifest)
    except ValueError:
        raise PermissionError(run_auth.INVALID_TOKEN) from None
    with db.no_autoflush:
        plugins = list((await db.scalars(select(AgentPluginGrant).where(
            AgentPluginGrant.installation_id == installation.installation_id,
            AgentPluginGrant.enabled.is_(True)).execution_options(populate_existing=True))).all())
        tasks = list((await db.scalars(select(AgentTaskGrant).where(
            AgentTaskGrant.task_id == task.task_id, AgentTaskGrant.access_kind == "read")
            .execution_options(populate_existing=True))).all())
    from app.services.agent_runtime import model_egress
    r5 = await model_egress.is_r5_task(db, task)
    if r5:
        deployment = await model_egress.task_deployment(db, task)
        expected_profile = model_egress.deployment_profile(deployment)
    trial = task_service.trial_for_target(db, installation, task.executor_user_id, target)
    if r5 and (trial is None or trial.profile != expected_profile):
        raise PermissionError(run_auth.INVALID_TOKEN)
    profile = "baseline" if trial is None else trial.profile
    current_source = await current_source_for_target(db, placeholder, target) if profile in {'local_d4_root_cause_text_v1', 'model_d5_proposal_v1', 'model_d5_proposal_r6_v1'} else None
    with db.no_autoflush:
        plugin_sources = list((await db.scalars(select(AgentPluginDerivedSourceScope).where(
            AgentPluginDerivedSourceScope.plugin_grant_id.in_([row.grant_id for row in plugins]))
            .execution_options(populate_existing=True))).all()) if current_source or r5 else []
        task_sources = list((await db.scalars(select(AgentTaskDerivedSourceScope).where(
            AgentTaskDerivedSourceScope.task_grant_id.in_([row.grant_id for row in tasks]))
            .execution_options(populate_existing=True))).all()) if current_source or r5 else []
    with db.no_autoflush:
        parents = dict((await db.execute(select(D4TaskParentGrant.task_grant_id, D4TaskParentGrant.plugin_grant_id)
            .where(D4TaskParentGrant.task_grant_id.in_([row.grant_id for row in tasks])))).all()) if current_source or r5 else {}
    p_scopes = {row.plugin_grant_id: scope_from_row(row) for row in plugin_sources}
    t_scopes = {row.task_grant_id: scope_from_row(row) for row in task_sources}
    if profile == model_egress.D4_PROFILE:
        from app.services.agent_runtime.derived_source_grants import validate_d4_input_source
        from types import SimpleNamespace
        candidates = {source for source in t_scopes.values() if source is not None
            and source.derived_projection_id == 'capa.d4.fmea_input.masked.v1'
            and source.target_report_id == task.target_capa_id}
        if len(candidates) != 1:
            raise PermissionError(run_auth.INVALID_TOKEN)
        selected = candidates.pop()
        current_source = await validate_d4_input_source(db, placeholder, target,
            SimpleNamespace(target_report_id=selected.target_report_id, fmea_id=selected.fmea_id, cause_node_id=selected.cause_node_id))
    basis_available = current_source is not None
    if r5 and current_source is None:
        # R5 chat can survive an absent/obsolete proof, but source permissions
        # cannot. Only original typed task coordinates and current metadata ACL
        # are considered here; no quality/node body is read or basis minted.
        from app.services.fmea_agent_sources import visible_fmea_source
        from app.services.capa_agent_capabilities import CAPA_D4_ROOT_CAUSE_TEXT_CONTRACT
        from app.services.agent.permissions.derived_sources import SourceUnavailable
        contract = CAPA_D4_ROOT_CAUSE_TEXT_CONTRACT
        candidates = {source for source in t_scopes.values() if source is not None
            and source.target_report_id == task.target_capa_id
            and source.fmea_id == target.fmea_ref_id
            and source.source_module == Module.FMEA
            and source.derived_projection_id == contract.capability_id
            and source.source_projection_id == contract.source_projection_id}
        if len(candidates) == 1:
            candidate = candidates.pop()
            try:
                visible = await visible_fmea_source(db, placeholder, candidate.fmea_id)
            except SourceUnavailable:
                visible = None
            if (visible is not None and visible.factory_id == target.factory_id
                    and visible.product_line_code == target.product_line_code):
                current_source = candidate
    decisions = []
    source_grant_pairs = []
    evidence_objects = {}
    scopes = await evidence_readers.grant_scopes(db, tasks) if profile == METADATA_PROFILE else {}
    required = set(manifest.required_capabilities)
    for capability in sorted(required | set(manifest.optional_capabilities)):
        spec = get_capability(capability, profile=profile)
        if spec is None:
            if capability in required:
                raise PermissionError(run_auth.INVALID_TOKEN)
            continue  # only server-owned canonical specs belong in the response
        admitted = set()
        runtime_kind = spec.kind == "context" or (
            spec.kind == "command"
            and profile in {model_egress.R5_PROFILE, model_egress.R6_PROFILE, model_egress.D4_PROFILE}
        )
        source_bound = capability in {TEXT_CAPABILITY, D4_FMEA_INPUT_CONTRACT.capability_id}
        if runtime_kind and spec.approval_floor == ApprovalFloor.DIRECT:
            for plugin in plugins:
                if plugin.capability_id != capability:
                    continue
                for grant in tasks:
                    if grant.capability_id != capability:
                        continue
                    if source_bound and parents.get(grant.grant_id) != plugin.grant_id:
                        continue
                    plugin_grant, task_grant = _grant(plugin), _grant(grant)
                    objects = {target.report_id}
                    if capability in EVIDENCE_MODULES:
                        if not plugin_grant or not plugin_grant.object_ids or not task_grant or not task_grant.object_ids:
                            continue
                        objects = {
                            object_id for object_id in plugin_grant.object_ids & task_grant.object_ids
                            if scopes.get(capability, {}).get(object_id) == (target.factory_id, target.product_line_code)
                        }
                    for object_id in objects:
                        decision = authorize(AccessAttempt(
                            spec, levels,
                            None if factories.accessible_factory_ids is None else frozenset(factories.accessible_factory_ids),
                            None if lines.mode == "ALL" else frozenset(lines.codes or []),
                            plugin_grant, task_grant, target.factory_id, object_id,
                            target.product_line_code, datetime.now(UTC),
                            identity_bypass_row_level_security=lines.mode == "ALL", catalog_profile=profile,
                            current_source=current_source, plugin_source_scope=p_scopes.get(plugin.grant_id),
                            task_source_scope=t_scopes.get(grant.grant_id),
                        ))
                        if decision.allowed and decision.approval_floor == ApprovalFloor.DIRECT:
                            admitted.add(object_id)
                            if source_bound:
                                source_grant_pairs.append((plugin.grant_id, grant.grant_id))
        if admitted and capability in EVIDENCE_MODULES:
            evidence_objects[capability] = frozenset(admitted)
        decisions.append(RuntimeCapability(id=capability, allowed=bool(admitted),
            required=capability in required, projection=spec.projection if spec.projection in {"masked", "raw"} else None))
    minimum = PROFILES[profile].required if profile in PROFILES else frozenset({task_service.TARGET_SUMMARY})
    if (not minimum <= required
            or any(item.required and not item.allowed for item in decisions)):
        raise PermissionError(run_auth.INVALID_TOKEN)
    # Preserve the actual scalar used in ALL canonical grant decisions. A later
    # target reread may see a different product line without reauthorizing it.
    return TaskAuthority(RequestScope(factories, target.factory_id, lines, user),
        tuple(decisions), target.product_line_code, trial, current_source,
        tuple(sorted(source_grant_pairs, key=lambda pair: (str(pair[0]), str(pair[1])))), basis_available, evidence_objects)


async def verify_runtime_identity(db: AsyncSession, token: str,
                                   binding: TenantBinding | None) -> RuntimeIdentity:
    # Dedicated signature/domain/type verification occurs before ANY identity lookup.
    run = await run_auth.verify_run_token(db, token, binding)
    with db.no_autoflush:
        task = await db.scalar(select(AgentTask).where(AgentTask.task_id == run.task_id)
            .execution_options(populate_existing=True))
        installation = await db.scalar(select(AgentPluginInstallation).where(
            AgentPluginInstallation.installation_id == run.installation_id)
            .execution_options(populate_existing=True))
    if task is None or installation is None:
        raise PermissionError(run_auth.INVALID_TOKEN)
    authority = await authorize_task(db, task, installation)
    claims = run_auth._claims(token)
    if claims.get("trial_binding_sha256") != (None if authority.trial is None else authority.trial.binding_sha256):
        raise PermissionError(run_auth.INVALID_TOKEN)
    from app.services.capa_d4_candidates import authorize_task_history
    await authorize_task_history(db, task.executor_user_id, task)
    return RuntimeIdentity(task, run, installation, binding, authority.scope, authority.capabilities,
        authority.target_product_line_code, token, authority.trial, authority.evidence_objects)


async def refresh_runtime_identity(db: AsyncSession, identity: RuntimeIdentity) -> RuntimeIdentity:
    """Re-resolve the FULL identity; an earlier scope is never delivery authority."""
    return await verify_runtime_identity(db, identity._token, identity.binding)


async def lock_runtime_identity(db: AsyncSession, identity: RuntimeIdentity, *,
                                final: bool = False) -> RuntimeIdentity:
    """INSTALL → TASK → RUN. Fence mutable ACLs only at final delivery.

    Slow reads and inference must leave revocation free to win. Once those
    reads finish, serialize sensitive handoff or mutation with ACL writers,
    then resolve canonical authority again under the transaction locks.
    """
    claims = run_auth._claims(identity._token)
    await run_auth._require_tenant(db, claims, identity.binding)
    with db.no_autoflush:
        installation = await db.scalar(select(AgentPluginInstallation).where(
            AgentPluginInstallation.installation_id == claims["installation_id"]).with_for_update()
            .execution_options(populate_existing=True))
        # Derive the lock target from this signed run, never mutable cached
        # RuntimeIdentity objects. A reference changing during the wait denies
        # instead of taking a second TASK lock after RUN (inverting lock order).
        task_id = await db.scalar(select(AgentRun.task_id).where(
            AgentRun.run_id == claims["run_id"], AgentRun.installation_id == claims["installation_id"]))
        if task_id is None:
            raise PermissionError(run_auth.INVALID_TOKEN)
        task = await db.scalar(select(AgentTask).where(AgentTask.task_id == task_id)
            .with_for_update().execution_options(populate_existing=True))
        locked_run = await db.scalar(select(AgentRun).where(AgentRun.run_id == claims["run_id"])
            .with_for_update().execution_options(populate_existing=True))
        if installation is None or task is None or locked_run is None or locked_run.task_id != task_id:
            raise PermissionError(run_auth.INVALID_TOKEN)
        if final:
            try:
                await fence.lock_control_target(db, task)
                await fence.lock_employee_acl(db, (task.executor_user_id,))
                await fence.lock_restart_grants(db, task, installation)
            except fence.ControlFenceBusy:
                # No partially loaded output or pending ACK may escape a race.
                raise PermissionError(run_auth.INVALID_TOKEN) from None
    return await refresh_runtime_identity(db, identity)


def require_capability(identity: RuntimeIdentity, capability_id: str) -> None:
    if not any(item.id == capability_id and item.allowed for item in identity.capabilities):
        raise PermissionError("Capability unavailable")


def require_delivery(identity: RuntimeIdentity, data_class: str, projection: str,
                     *, controlled_egress: bool = False, delivery_kind: str = 'context') -> None:
    require_installation_delivery(identity.binding, identity.installation, data_class, projection,
        controlled_egress=controlled_egress, trial=identity.trial, delivery_kind=delivery_kind)


def require_installation_delivery(binding: TenantBinding | None, plugin: AgentPluginInstallation,
                                  data_class: str, projection: str, *, controlled_egress: bool = False,
                                  trial: TrialAdmission | None = None, delivery_kind: str = 'context') -> None:
    """Server deployment policy, usable before a paused Run can acquire a JWT.

    The caller must independently resolve current task/plugin authority. This
    guard never grants identity or trusts plugin manifest/header assertions.
    """
    tenant_id = "single" if binding is None else str(binding.tenant_id)
    trusted = (tenant_id, plugin.installation_id, plugin.plugin_version) in TRUSTED_DELIVERY_DEPLOYMENTS
    if trial is not None:
        trusted = (trial.profile in PROFILES and isinstance(binding, TenantBinding)
            and binding.mode == "business" and trial.installation_id == plugin.installation_id
            and trial.expires_at > datetime.now(UTC))
    legacy = {('context', 'internal', 'masked'), ('message', 'restricted', 'raw')}
    allowed = frozenset((classification, form, 'plugin', str(plugin.installation_id))
        for kind, classification, form in legacy if kind == delivery_kind) if trusted else frozenset()
    if trusted and trial is not None:
        allowed = frozenset((classification, form, 'plugin', str(plugin.installation_id))
                            for kind, classification, form in PROFILES[trial.profile].deliveries if kind == delivery_kind)
    if not can_deliver(DeliveryAttempt(data_class, projection, str(plugin.installation_id),
            "plugin", allowed, controlled_egress)):
        raise PermissionError("Delivery unavailable")


async def get_capabilities(db: AsyncSession, identity: RuntimeIdentity) -> RuntimeCapabilities:
    current = await refresh_runtime_identity(db, identity)
    return RuntimeCapabilities(capabilities=list(current.capabilities))
