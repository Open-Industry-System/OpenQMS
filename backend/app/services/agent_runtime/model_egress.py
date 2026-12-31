"""Platform-owned R5 recipient resolution; plugins cannot choose body or URL."""
import asyncio
from dataclasses import asdict, dataclass
import hashlib
import hmac
import ipaddress
import json
import re
import socket
from threading import BoundedSemaphore
from urllib.parse import urlsplit
from uuid import UUID, uuid4
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text

from app.models.agent_model_deployment import AgentModelDeployment, AgentTaskModelBinding
from app.models.audit import AuditLog
from app.services.agent_runtime.controlled_policies import select_controlled_pilot

R5_PROFILE = 'model_d5_proposal_v1'
R6_PROFILE = 'model_d5_proposal_r6_v1'
D4_PROFILE = 'model_d4_candidate_v1'
R5_PLUGIN_KEY = 'openqms.controlled-d5-model'
UNAVAILABLE = 'Model deployment unavailable'
CONFIG_FIELDS = ('deployment_id', 'name', 'version', 'tenant_generation', 'kind', 'provider',
    'model', 'base_url', 'allowed_addresses', 'credential_ref', 'executor_pins', 'created_by')


class DeploymentCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    name: str = Field(min_length=1, max_length=100)
    version: str = Field(min_length=1, max_length=40)
    kind: str
    provider: Literal['openai']
    api_protocol: Literal['chat_completions', 'responses'] = 'chat_completions'
    model: str = Field(min_length=1, max_length=100)
    base_url: str = Field(repr=False)
    allowed_addresses: list[str] = Field(min_length=1, max_length=10, repr=False)
    credential_ref: str = Field(min_length=1, max_length=100, repr=False)
    profile: Literal['model_pfmea_impact_v1'] | None = None


class InferenceRequest(BaseModel):
    # Only operation/turn cursors cross this API. Sources and conversation
    # always come from current server-owned task/run state.
    model_config = ConfigDict(extra='forbid', frozen=True)
    operation: Literal['propose_d5', 'propose_d4', 'workflow', 'agent'] = 'propose_d5'
    turn: int = Field(default=0, ge=0, le=8, strict=True)


def _namespace(db):
    from app.core.tenant_transaction import TenantBinding
    binding = db.info.get('tenant_binding')
    if not isinstance(binding, TenantBinding) or binding.mode != 'business':
        raise PermissionError(UNAVAILABLE)
    return binding


def _digest(db, row):
    from app.config import settings
    data = {key: str(getattr(row, key)) if key.endswith('_id') or key == 'created_by' else getattr(row, key) for key in CONFIG_FIELDS}
    protocol = _api_protocol(row)
    if protocol == 'responses':
        data['api_protocol'] = protocol
    data['tenant_id'] = str(_namespace(db).tenant_id)
    raw = json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    return hmac.new(settings.SECRET_KEY.encode(), b'openqms.r5.model-deployment.v1\n'+raw, hashlib.sha256).hexdigest()


def _api_protocol(row):
    # Existing approvals retain their exact v1 HMAC. The immutable row trigger
    # protects the new column; switching either direction changes/rejects HMAC.
    protocol = getattr(row, 'api_protocol', 'chat_completions')
    if protocol not in {'chat_completions', 'responses'} or (protocol == 'responses' and row.provider != 'openai'):
        raise PermissionError(UNAVAILABLE)
    return protocol


def _addresses(base_url):
    u = urlsplit(base_url)
    if (u.scheme not in {'http','https'} or not u.hostname or u.username or u.password
            or u.query or u.fragment or any(ord(c) <= 32 or ord(c) == 127 for c in base_url)):
        raise ValueError(UNAVAILABLE)
    addresses = sorted({str(ipaddress.ip_address(row[4][0])) for row in socket.getaddrinfo(
        u.hostname, u.port or (443 if u.scheme == 'https' else 80), type=socket.SOCK_STREAM)})
    if u.scheme != 'https' and not all(ipaddress.ip_address(ip).is_loopback for ip in addresses):
        raise ValueError(UNAVAILABLE)
    return addresses


def require_local_impact_recipient(kind, allowed_addresses):
    if (kind != 'local' or not allowed_addresses
            or not all(ipaddress.ip_address(address).is_loopback for address in allowed_addresses)):
        raise ValueError(UNAVAILABLE)


def _pins(pilot):
    approval = pilot.approval
    pins = dict(policy_sha256=pilot.fingerprint(), artifact_sha256=approval.artifact_sha256,
        interpreter_sha256=approval.interpreter_sha256, launcher_sha256=approval.launcher_sha256)
    if pilot.profile in {R6_PROFILE, D4_PROFILE}:
        pins['profile'] = pilot.profile
    return pins


def deployment_pilot(db, row, *, installation_id=None):
    fingerprint = row.executor_pins.get('policy_sha256')
    if not isinstance(fingerprint, str):
        raise PermissionError(UNAVAILABLE)
    pilot = select_controlled_pilot(db, installation_id=installation_id, policy_sha256=fingerprint)
    if pilot is None or row.executor_pins != _pins(pilot):
        raise PermissionError(UNAVAILABLE)
    pilot.approval.verify()
    return pilot


def _approved_recipient(pilot, row):
    from app.services.agent_runtime.r5_executor import ApprovedRecipient
    try:
        target = ApprovedRecipient.model_validate(row, from_attributes=True)
    except ValueError:
        raise PermissionError(UNAVAILABLE) from None
    matches = [entry for entry in pilot.model_recipients if entry == target]
    if len(matches) != 1:
        raise PermissionError(UNAVAILABLE)
    return matches[0]


def deployment_profile(row):
    profile = row.executor_pins.get('profile', R5_PROFILE)
    if profile not in {R5_PROFILE, R6_PROFILE, D4_PROFILE}:
        raise PermissionError(UNAVAILABLE)
    return profile


async def register_deployment(db, actor, request, *, installation_id=None):
    from app.services.agent_runtime.plugin_registry import _require_current_admin
    await _require_current_admin(db, actor)
    request = DeploymentCreate.model_validate(request)
    if request.kind not in {'local','cloud'} or request.provider != 'openai':
        raise ValueError(UNAVAILABLE)
    if request.profile is None:
        pilot = select_controlled_pilot(db, installation_id=installation_id)
        if pilot is None:
            raise PermissionError(UNAVAILABLE)
        pilot.approval.verify()
        pins = _pins(pilot)
    else:
        from app.services.agent_runtime.pfmea_impact_activation import admin_enrollment

        require_local_impact_recipient(request.kind, request.allowed_addresses)
        pilot, pins = await admin_enrollment(db, installation_id=installation_id)
    _approved_recipient(pilot, request)
    if _addresses(request.base_url) != sorted(request.allowed_addresses):
        raise ValueError(UNAVAILABLE)
    row = AgentModelDeployment(deployment_id=uuid4(), **request.model_dump(exclude={'profile'}),
        tenant_generation=_namespace(db).generation, executor_pins=pins, created_by=actor.user_id,
        enabled=True)
    row.config_hmac = _digest(db, row)
    await _require_current_admin(db, actor)
    from sqlalchemy.exc import IntegrityError
    await db.flush()
    try:
        async with db.begin_nested():
            db.add(row)
            db.add(AuditLog(table_name='agent_model_deployments', record_id=row.deployment_id,
                action='APPROVE_MODEL_DEPLOYMENT', operated_by=actor.user_id,
                changed_fields={'deployment_id':str(row.deployment_id),'version':row.version}))
            await db.flush()
    except IntegrityError as exc:
        driver_error = exc.orig.__cause__
        if (getattr(exc.orig, 'sqlstate', None) == '23505'
                and getattr(driver_error, 'constraint_name', None) == 'uq_model_deployment_version'):
            raise ValueError('Model deployment version conflicts') from None
        raise
    return row


async def deployment(db, deployment_id, *, lock=False, installation_id=None):
    from app.services.agent_runtime.task_service import _require_namespace
    await _require_namespace(db)
    q = select(AgentModelDeployment).where(AgentModelDeployment.deployment_id == deployment_id)
    if lock: q = q.with_for_update()
    with db.no_autoflush:
        row = await db.scalar(q.execution_options(populate_existing=True))
    if row is None or not row.enabled or row.tenant_generation != _namespace(db).generation:
        raise PermissionError(UNAVAILABLE)
    if not hmac.compare_digest(row.config_hmac, _digest(db, row)):
        raise PermissionError(UNAVAILABLE)
    pilot = deployment_pilot(db, row, installation_id=installation_id)
    _approved_recipient(pilot, row)
    try:
        addresses = _addresses(row.base_url)
    except (OSError,ValueError):
        raise PermissionError(UNAVAILABLE) from None
    if addresses != sorted(row.allowed_addresses):
        raise PermissionError(UNAVAILABLE)
    return row


async def revoke_deployment(db, actor, deployment_id):
    from app.services.agent_runtime.plugin_registry import _require_current_admin
    await _require_current_admin(db, actor)
    row = await db.scalar(select(AgentModelDeployment).where(
        AgentModelDeployment.deployment_id == deployment_id).with_for_update().execution_options(populate_existing=True))
    await _require_current_admin(db, actor)
    if row is None: raise LookupError(UNAVAILABLE)
    row.enabled = False
    db.add(AuditLog(table_name='agent_model_deployments', record_id=row.deployment_id,
        action='REVOKE_MODEL_DEPLOYMENT', operated_by=actor.user_id,
        changed_fields={'deployment_id':str(row.deployment_id),'version':row.version}))
    await db.flush()


async def selectable_deployments(db, scope):
    from app.services.agent_runtime.task_service import _current_access
    await _current_access(db, scope)
    ids = list(await db.scalars(select(AgentModelDeployment.deployment_id).where(AgentModelDeployment.enabled.is_(True))))
    out = []
    for key in ids:
        try: row = await deployment(db, key)
        except (PermissionError, ValueError, OSError): continue
        pilot = select_controlled_pilot(db, policy_sha256=row.executor_pins['policy_sha256'])
        if pilot is not None:
            out.append(dict(deployment_id=row.deployment_id, name=row.name, version=row.version,
                kind=row.kind, profile=deployment_profile(row), installation_id=pilot.installation_id))
    return out


async def task_deployment(db, task, *, lock=False):
    with db.no_autoflush:
        binding = await db.scalar(select(AgentTaskModelBinding).where(
            AgentTaskModelBinding.task_id == task.task_id).execution_options(populate_existing=True))
    if binding is None: raise PermissionError(UNAVAILABLE)
    row = await deployment(db, binding.deployment_id, lock=lock, installation_id=task.preferred_installation_id)
    if binding.config_hmac != row.config_hmac: raise PermissionError(UNAVAILABLE)
    return row


async def is_r5_task(db, task):
    # Classification only. Missing binding on the dedicated plugin remains R5
    # (corrupt), never a fallback to the old fixed-message profile.
    from app.models.agent_plugin import AgentPluginInstallation
    with db.no_autoflush:
        pinned = await db.scalar(select(AgentTaskModelBinding.task_id).where(AgentTaskModelBinding.task_id == task.task_id))
        key = await db.scalar(select(AgentPluginInstallation.plugin_key).where(
            AgentPluginInstallation.installation_id == task.preferred_installation_id))
    return pinned is not None or key == R5_PLUGIN_KEY


# This cap covers the entire JSON envelope, including fields the SDK will
# discard. The existing 256 KiB limit for retained Responses items still applies.
_MODEL_RESPONSE_BYTES = 512 * 1024
_MODEL_TIMEOUT_SECONDS = 30
_MODEL_SLOTS = BoundedSemaphore(4)
_JSON_CONTENT_TYPE = re.compile(r'application/json(?:\s*;\s*charset\s*=\s*(?:utf-8|"utf-8"))?', re.I | re.ASCII)


async def _bounded_response(response: httpx.Response) -> httpx.Response:
    """Consume the raw stream before httpx or an SDK can decode or buffer it."""
    headers = response.headers
    lengths = headers.get_list('content-length')
    transfer = headers.get('transfer-encoding', '').strip().lower()
    if (response.status_code != 200
            or not _JSON_CONTENT_TYPE.fullmatch(headers.get('content-type', '').strip())
            or headers.get('content-encoding', 'identity').strip().lower() != 'identity'
            or transfer not in {'', 'chunked'} or (transfer and lengths)):
        raise PermissionError(UNAVAILABLE)
    declared = None
    if lengths:
        if len(lengths) != 1 or not re.fullmatch('[0-9]{1,20}', lengths[0]):
            raise PermissionError(UNAVAILABLE)
        declared = int(lengths[0])
        if not 0 < declared <= _MODEL_RESPONSE_BYTES:
            raise PermissionError(UNAVAILABLE)

    limit = declared if declared is not None else _MODEL_RESPONSE_BYTES
    body = bytearray()
    async for chunk in response.aiter_raw():
        if len(body) + len(chunk) > limit:
            raise PermissionError(UNAVAILABLE)
        body.extend(chunk)
    if not body or (declared is not None and declared != len(body)) or b'\0' in body:
        raise PermissionError(UNAVAILABLE)
    try:
        body.decode('utf-8')
    except UnicodeDecodeError:
        raise PermissionError(UNAVAILABLE) from None
    # Only the checked identity bytes cross this boundary. Do not replay peer
    # compression, cookies, transfer framing or SDK retry instructions.
    return httpx.Response(200, headers={'Content-Type': 'application/json'}, content=bytes(body))


class PinnedTransport(httpx.AsyncBaseTransport):
    """No DNS at connect time, redirects, proxies, retries or alternate host."""
    def __init__(self, row):
        self._sent = False
        self.origin = httpx.URL(row.base_url)
        protocol = _api_protocol(row)
        suffix = '/responses' if protocol == 'responses' else ('/chat/completions' if row.provider == 'openai' else '/messages')
        self.endpoint = self.origin.path.rstrip('/') + suffix
        self.address = sorted(row.allowed_addresses)[0]
        self.transport = httpx.AsyncHTTPTransport(verify=True, retries=0, trust_env=False)

    async def handle_async_request(self, request):
        if (request.method != 'POST' or request.url.scheme != self.origin.scheme
                or request.url.host != self.origin.host or request.url.port != self.origin.port
                or request.url.path != self.endpoint or request.url.query):
            raise PermissionError(UNAVAILABLE)
        # One approved delivery attempt owns this transport. Reject excess
        # requests immediately instead of queuing while holding business locks.
        if self._sent or not _MODEL_SLOTS.acquire(blocking=False):
            raise PermissionError(UNAVAILABLE)
        self._sent = True
        try:
            request.headers['Host'] = self.origin.netloc.decode()
            request.headers['Accept-Encoding'] = 'identity'
            request.extensions['sni_hostname'] = self.origin.host
            request.url = request.url.copy_with(host=self.address)
            async with asyncio.timeout(_MODEL_TIMEOUT_SECONDS):
                response = await self.transport.handle_async_request(request)
                try:
                    return await _bounded_response(response)
                finally:
                    await response.aclose()
        except TimeoutError:
            raise PermissionError(UNAVAILABLE) from None
        finally:
            _MODEL_SLOTS.release()

    async def aclose(self):
        await self.transport.aclose()


async def infer(db, identity, request):
    from app.services.agent_runtime import runtime_access, d5_commands
    from app.services import capa_d5_proposals
    request = InferenceRequest.model_validate(request)
    profile = None if identity.trial is None else identity.trial.profile
    if request.operation == 'agent':
        from app.services.agent_runtime import pi_workflow
        if request.turn != 0 or profile not in {D4_PROFILE, R5_PROFILE, R6_PROFILE}:
            raise PermissionError(UNAVAILABLE)
        return await pi_workflow.run(db, identity)
    if request.operation != 'workflow' and profile in {D4_PROFILE, R6_PROFILE}:
        from app.services.agent_runtime.message_delivery_policy import initial_revision_message
        if await initial_revision_message(db, identity.task.task_id) is not None:
            raise PermissionError(UNAVAILABLE)
    if profile == D4_PROFILE:
        from app.services.agent_runtime import d4_candidate_workflow
        if request.operation == 'workflow':
            return await d4_candidate_workflow.next_turn(db, identity, request.turn)
        if request.operation != 'propose_d4':
            raise PermissionError(UNAVAILABLE)
        return await d4_candidate_workflow.infer(db, identity)
    if request.operation == 'propose_d4':
        raise PermissionError(UNAVAILABLE)
    if request.operation == 'workflow':
        from app.services.agent_runtime import model_workflow
        return await model_workflow.next_turn(db, identity, request.turn)
    current = await runtime_access.lock_runtime_identity(db, identity)
    d5_commands.require_r5_admission(current)
    # The only context coordinate comes from CURRENT canonical task authority.
    authority = await runtime_access.authorize_task(db, current.task, current.installation)
    source = authority.current_source
    if source is None or not authority.basis_available: raise PermissionError(UNAVAILABLE)
    snapshot = await capa_d5_proposals.build_d5_context(db, current, source_queries=[
        dict(projection_id=source.source_projection_id, fmea_id=str(source.fmea_id), node_id=source.cause_node_id)])
    result = await send_context(db, current, snapshot=snapshot, messages=[
        {'role':'system','content':'Propose a D5 corrective measure using only the supplied evidence.'},
        {'role':'user','content':json.dumps(snapshot.context, ensure_ascii=False)}], tools=[])
    # Provider continuation is platform-only, never an inference HTTP DTO.
    result.pop('response_items', None)
    return result


async def delivery_client(db, task, deployment_id):
    """Reacquire the original binding after committing the control attempt."""
    row = await task_deployment(db, task, lock=True)
    if row.deployment_id != deployment_id:
        raise PermissionError(UNAVAILABLE)
    pilot = deployment_pilot(db, row, installation_id=task.preferred_installation_id)
    return build_approved_client(db, pilot, row)


def build_approved_client(db, pilot, row):
    from app.services.agent import provider_adapter

    recipient = _approved_recipient(pilot, row)
    resolver = db.info.get('r5_credential_resolver')
    if not callable(resolver): raise PermissionError(UNAVAILABLE)
    secret = resolver(recipient)
    if not isinstance(secret, str) or not secret: raise PermissionError(UNAVAILABLE)
    options = {'transport': PinnedTransport(row)}
    if _api_protocol(row) == 'responses':
        options['api_protocol'] = 'responses'
    return provider_adapter.build_deployment_client(recipient.provider, recipient.model, recipient.base_url, secret, **options)


@dataclass(frozen=True)
class _Attempt:
    """Only immutable scalars survive the transaction boundary, never live ORM authority."""
    task_id: str
    run_id: str
    lease_epoch: int
    accepted_sequence: int
    deployment_id: str
    version: str
    config_hmac: str
    authority_version: str
    snapshot_hmac: str | None


# xmin is compared only across a single, time-bounded turn. Detect an ACL
# revoke/restore even when the final visible permissions are identical. It
# supplements (never replaces) full identity, policy and source authorization.
_AUTHORITY_VERSIONS = text("""
    SELECT
        (SELECT xmin::text FROM users WHERE user_id=:actor),
        (SELECT xmin::text FROM role_definitions WHERE id=:role),
        ARRAY(SELECT xmin::text FROM role_permissions WHERE role_id=:role ORDER BY id),
        ARRAY(SELECT xmin::text FROM user_factories WHERE user_id=:actor ORDER BY id),
        ARRAY(SELECT xmin::text FROM user_product_lines WHERE user_id=:actor ORDER BY id),
        (SELECT xmin::text FROM agent_plugin_installations WHERE installation_id=:plugin),
        ARRAY(SELECT xmin::text FROM agent_plugin_grants WHERE installation_id=:plugin ORDER BY grant_id),
        ARRAY(SELECT xmin::text FROM agent_task_grants WHERE task_id=:task ORDER BY grant_id),
        ARRAY(SELECT xmin::text FROM agent_plugin_derived_source_scopes WHERE plugin_grant_id IN
            (SELECT grant_id FROM agent_plugin_grants WHERE installation_id=:plugin) ORDER BY scope_id),
        ARRAY(SELECT xmin::text FROM agent_task_derived_source_scopes WHERE task_grant_id IN
            (SELECT grant_id FROM agent_task_grants WHERE task_id=:task) ORDER BY scope_id),
        ARRAY(SELECT xmin::text FROM agent_d4_task_parent_grants WHERE task_grant_id IN
            (SELECT grant_id FROM agent_task_grants WHERE task_id=:task) ORDER BY task_grant_id)
""")


async def _admit_attempt(db, identity, snapshot, expected=None):
    from app.services import capa_d4_candidates, capa_d5_proposals
    from app.services.agent_runtime import d5_commands, runtime_access
    from app.services.agent_runtime.d4_text_delivery import _lock_authority_inputs
    from app.services.capa_r6_delivery import require_current_root_use

    if identity.trial is not None and identity.trial.profile == D4_PROFILE:
        from app.services.capa_entry_switch import require_generation_enabled
        require_generation_enabled()
        current = await capa_d4_candidates.current_inputs(db, identity, snapshot=snapshot, lock=True)
    else:
        if snapshot is not None:
            current, _, _ = await capa_d5_proposals.validate_d5_context_for_release(db, identity, snapshot=snapshot)
        else:
            current = await runtime_access.lock_runtime_identity(db, identity)
            await _lock_authority_inputs(db, current)
            current = await runtime_access.refresh_runtime_identity(db, current)
        d5_commands.require_r5_admission(current)
        await require_current_root_use(db, current)
    row = await task_deployment(db, current.task, lock=True)
    versions = (await db.execute(_AUTHORITY_VERSIONS, dict(
        actor=current.task.executor_user_id, role=current.scope.user.role_id,
        plugin=current.installation.installation_id, task=current.task.task_id,
    ))).one()
    pin = _Attempt(
        str(current.task.task_id), str(current.run.run_id), current.run.lease_epoch,
        current.run.accepted_message_seq, str(row.deployment_id), row.version, row.config_hmac,
        hashlib.sha256(json.dumps(list(versions)).encode()).hexdigest(),
        None if snapshot is None else snapshot.signature,
    )
    if expected is not None and pin != expected:
        raise PermissionError(UNAVAILABLE)
    return current, pin


async def send_context(db, identity, *, snapshot, messages, tools):
    from app.services import capa_d4_candidates, capa_d5_proposals
    from app.services.agent import provider_adapter
    from app.services.egress_guard import suppress_sdk_payload_logs

    current, attempt = await _admit_attempt(db, identity, snapshot)
    deployment_id = UUID(attempt.deployment_id)
    audit = dict(table_name='agent_model_deployments', record_id=deployment_id,
                 operated_by=current.task.executor_user_id, factory_id=current.task.factory_id)
    attempt_id = uuid4()
    try:
        db.add(AuditLog(**audit, log_id=attempt_id, action='MODEL_EGRESS_ATTEMPT',
                        correlation_id=current.run.run_id, changed_fields=asdict(attempt)))
        await db.commit()
        current, _ = await _admit_attempt(db, current, snapshot, attempt)
        client = await delivery_client(db, current.task, deployment_id)
        try:
            # Release INSTALL, TASK, RUN, source, ACL and deployment locks.
            # Neither the provider request nor transport shutdown owns a transaction.
            await db.commit()
            with suppress_sdk_payload_logs():
                turn = await provider_adapter.chat_with_tools(client, messages, tools)
            current, _ = await _admit_attempt(db, current, snapshot, attempt)
            if snapshot is not None:
                if current.trial.profile == D4_PROFILE:
                    await capa_d4_candidates.record_delivery(db, current, snapshot)
                else:
                    await capa_d5_proposals.record_delivered_basis(db, current, snapshot=snapshot)
            db.add(AuditLog(**audit, action='MODEL_EGRESS_COMPLETED', correlation_id=attempt_id,
                            changed_fields=dict(task_id=attempt.task_id, run_id=attempt.run_id,
                                                deployment_id=attempt.deployment_id, version=attempt.version)))
            await db.commit()
        except BaseException:
            # Do not keep failed receipt locks across transport cleanup.
            await db.rollback()
            raise
        finally:
            await client.client.close()
        # Receipt persistence is not permission to release the response to Pi.
        await _admit_attempt(db, current, snapshot, attempt)
    except Exception:
        await db.rollback()
        raise PermissionError(UNAVAILABLE) from None
    result = dict(content=turn.content, tool_calls=turn.tool_calls,
                  deployment_id=deployment_id, version=attempt.version)
    if getattr(turn, 'response_items', None) is not None:
        result['response_items'] = turn.response_items
    return result


async def project_binding(db, task):
    """Historical receiver identity remains visible after revocation/versioning."""
    with db.no_autoflush:
        pin = await db.get(AgentTaskModelBinding, task.task_id, populate_existing=True)
        row = None if pin is None else await db.get(AgentModelDeployment, pin.deployment_id, populate_existing=True)
    if pin is not None and (row is None or pin.config_hmac != row.config_hmac or not hmac.compare_digest(row.config_hmac, _digest(db,row))):
        raise PermissionError(UNAVAILABLE)
    task.model_deployment = None if row is None else dict(deployment_id=row.deployment_id,name=row.name,version=row.version,profile=deployment_profile(row))
    return task
