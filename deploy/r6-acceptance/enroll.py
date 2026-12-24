"""Enroll one synthetic R6 fixture through the host-owned shared preview deployment."""

import asyncio
from datetime import UTC, datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import stat
import sys
from urllib.parse import urlsplit


PRIVATE = Path('/run/openqms-r6-acceptance')
POLICY = PRIVATE / 'policies.json'
ADMIN_EMAIL = 'r6-enrollment@example.test'
DB_NAME = 'qms_preview'
CREDENTIAL_REF = 'r5-env:R5_MODEL_CREDENTIAL_R6_ACCEPTANCE'
PROFILES = {
    'model_d4_candidate_v1': ('d4', 'r6-d4-acceptance'),
    'model_d5_proposal_r6_v1': ('d5', 'r6-d5-acceptance'),
}
PIN_FIELDS = {'artifact', 'artifact_sha256', 'interpreter', 'interpreter_sha256',
              'launcher_sha256', 'linux_runner_sha256'}
ISSUANCE_RECORD = 'issuance.sha256'
SHARED_ROLES = {'engineer': 'field_qe', 'manager': 'manager'}
INITIALIZER = '/run/openqms-preview-initialize.py'


def demo_accounts():
    # The same trusted, read-only initializer supplies the login page build.
    public = runpy.run_path(INITIALIZER)
    viewer = public['PUBLIC_VIEWER']
    accounts = {viewer['username']: ('viewer', viewer['password'])}
    for name, (source, _, password) in public['PUBLIC_DEMO_USERS'].items():
        accounts[name] = (SHARED_ROLES[source], password)
    if {name: role for name, (role, _) in accounts.items()} != {
        'viewer': 'viewer', 'demo-engineer': 'field_qe', 'demo-manager': 'manager',
    }:
        raise ValueError('unexpected public demo roles')
    return accounts


def checked_request(data, env, *, now):
    if not isinstance(data, dict) or set(data) != {
        'lease', 'expires_at', 'shared_passwords', 'model', 'base_url', 'api_port', 'artifacts'
    }:
        raise ValueError('invalid R6 enrollment input')
    lease = data['lease']
    target = urlsplit(env.get('DATABASE_URL', ''))
    if (not isinstance(lease, str) or not re.fullmatch('[0-9a-f]{32}', lease)
            or env.get('OPENQMS_R6_ACCEPTANCE_LEASE') != lease
            or env.get('TENANT_MODE') != 'dev'
            or env.get('AGENT_TASK_RUNTIME_ENABLED') != 'true'
            or env.get('AGENT_R5_CONTROLLED_ENABLED') != 'true'
            or env.get('AGENT_R5_CONTROLLED_POLICY_FILE') != str(POLICY)
            or target.scheme != 'postgresql+asyncpg' or target.hostname != 'db'
            or target.path != '/'+DB_NAME or target.query or target.fragment
            or sys.platform != 'linux' or os.getuid() != 2002 or os.getgid() != 2002):
        raise ValueError('R6 enrollment requires the isolated shared preview')
    if (type(data['expires_at']) is not int or not now < data['expires_at'] <= now + 72 * 3600
            or not isinstance(data['model'], str) or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._:-]{0,99}', data['model'])
            or data['base_url'] != 'http://127.0.0.1:18563/v1'
            or type(data['api_port']) is not int or data['api_port'] != 8000):
        raise ValueError('invalid R6 enrollment bindings')
    passwords = data['shared_passwords']
    if (not isinstance(passwords, dict) or set(passwords) != set(SHARED_ROLES)
            or not all(isinstance(value, str) and re.fullmatch('[A-Za-z0-9_-]{48}', value)
                       for value in passwords.values())
            or len(set(passwords.values())) != len(SHARED_ROLES)):
        raise ValueError('invalid R6 shared credentials')
    artifacts = data['artifacts']
    if not isinstance(artifacts, dict) or set(artifacts) != set(PROFILES):
        raise ValueError('both R6 artifact pin sets are required')
    for pins in artifacts.values():
        if (not isinstance(pins, dict) or set(pins) != PIN_FIELDS
                or not all(isinstance(value, str) for value in pins.values())
                or not all(re.fullmatch('[0-9a-f]{64}', pins[key]) for key in PIN_FIELDS
                           if key.endswith('_sha256'))
                or pins['artifact'] != '/app/examples/d5_proposal_agent.py'
                or pins['interpreter'] != str(Path(sys.executable).resolve(strict=True))):
            raise ValueError('invalid R6 executor pins')
    return data


def open_private(directory, filename, flags):
    descriptor = os.open(filename, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
    info = os.fstat(descriptor)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_gid != os.getgid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
        os.close(descriptor)
        raise ValueError('invalid private R6 enrollment file')
    return descriptor


def issuance_digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def bind_issuance(directory, digest):
    # Root chooses this lease and the private shared credentials. Store only the request digest
    # so concurrent retries cannot replace accounts, approvals, or the test window.
    digest = digest.encode()
    try:
        descriptor = open_private(directory, ISSUANCE_RECORD, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    except FileExistsError:
        with os.fdopen(open_private(directory, ISSUANCE_RECORD, os.O_RDONLY), 'rb') as stream:
            if stream.read(65) != digest:
                raise ValueError('R6 enrollment identity changed')
        return False
    with os.fdopen(descriptor, 'wb') as stream:
        stream.write(digest)
        stream.flush()
        os.fsync(stream.fileno())
    os.fsync(directory)
    return True


def publish_policy(directory, entries):
    name = '.policies-' + secrets.token_hex(16)
    try:
        with os.fdopen(open_private(directory, name, os.O_WRONLY | os.O_CREAT | os.O_EXCL), 'w') as stream:
            json.dump({'schema_version': 4, 'entries': entries}, stream, separators=(',', ':'))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, POLICY.name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            pass


async def prepare_tenant(data, *, digest, first):
    from app.database import async_session
    from app.models.tenant import Tenant
    from app.schemas.platform import TenantCreateRequest
    from app.services.tenant_migrator import provision_new, resume_tenant
    from sqlalchemy import select, text

    slug = 'r6-' + data['lease']
    request = TenantCreateRequest(name='R6 synthetic lease '+digest, slug=slug,
        admin_email=ADMIN_EMAIL, admin_password=secrets.token_urlsafe(36))
    async with async_session() as db:
        if await db.scalar(text('SELECT current_database()')) != DB_NAME:
            raise ValueError('wrong R6 preview database')
        existing = await db.scalar(select(Tenant).where(Tenant.slug == slug))
    if existing is None:
        return await provision_new(request)
    if (first or existing.name != request.name or existing.subdomain != slug
            or existing.schema_name != 'tenant_' + slug.replace('-', '_')):
        raise ValueError('R6 acceptance tenant collision')
    if existing.status == 'active':
        return existing
    if existing.status not in {'pending', 'provisioning', 'failed'}:
        raise ValueError('R6 acceptance tenant is unavailable')
    return await resume_tenant(existing.id, bootstrap_request=request)


def approved_recipient(data):
    return dict(kind='cloud', provider='openai', api_protocol='responses', model=data['model'],
        base_url=data['base_url'], allowed_addresses=['127.0.0.1'], credential_ref=CREDENTIAL_REF)


def policy_entry(data, binding, installation, profile):
    return dict(data['artifacts'][profile], schema_version=3, profile=profile,
        model_recipients=[approved_recipient(data)],
        tenant_id=str(binding.tenant_id), tenant_generation=binding.generation,
        installation_id=str(installation.installation_id), credential_epoch=0,
        plugin_version=installation.plugin_version, platform_port=data['api_port'],
        expires_at=datetime.fromtimestamp(data['expires_at'], UTC).isoformat())


async def prepare_fixture(db, tenant, data):
    from app.core.security import hash_password
    from app.services.agent_runtime.r6_acceptance_scope import CAUSE, fixture_id
    from app.models.audit import AuditLog
    from app.models.capa import CAPAEightD
    from app.models.factory import Factory, UserFactory
    from app.models.fmea import FMEADocument
    from app.models.product_line import ProductLine
    from app.models.role import RoleDefinition, UserProductLine
    from app.models.user import User
    from sqlalchemy import select

    admin = (await db.scalars(select(User).where(User.username == ADMIN_EMAIL))).one()
    report_id, fmea_id = (fixture_id(tenant.slug, record) for record in ('8d', 'fmea'))
    report = await db.get(CAPAEightD, report_id)
    if report is not None:
        return admin, report, fmea_id, False

    roles = {role.role_key: role.id for role in await db.scalars(select(RoleDefinition))}
    default_line = (await db.scalars(select(ProductLine).where(ProductLine.code == 'DC-DC-100'))).one()
    factory = Factory(code='R6-ACCEPTANCE', name='R6 合成验收工厂', is_active=True)
    db.add(factory)
    await db.flush()
    line = ProductLine(code='R6-ACCEPTANCE', name='R6 合成验收产线', factory_id=factory.id, is_active=True)
    db.add(line)
    await db.flush()
    db.add_all([UserFactory(user_id=admin.user_id, factory_id=line.factory_id),
        UserProductLine(user_id=admin.user_id, product_line_code=line.code)])

    demo = demo_accounts()
    accounts = demo | {name: (role, data['shared_passwords'][name])
                              for name, role in SHARED_ROLES.items()}
    users = {}
    for name, (role, password) in accounts.items():
        # Public demo roles keep their ordinary scope. The R6 sample is the
        # initial factory only for those roles, never for the private D4 pair.
        lines = (line, default_line) if name in demo else (default_line,)
        user = User(username=name, display_name=name, password_hash=hash_password(password),
            role_id=roles[role], legacy_role=role, factory_id=lines[0].factory_id,
            factory_grants_registered=True, is_active=True)
        db.add(user)
        await db.flush()
        users[name] = user.user_id
        for scope in lines:
            db.add_all([UserFactory(user_id=user.user_id, factory_id=scope.factory_id),
                UserProductLine(user_id=user.user_id, product_line_code=scope.code)])
    # Open the draft in the table, keeping the D4 source bound to CAUSE alone.
    # The second cause has no detection rating yet and must not show a low AP.
    fmea = FMEADocument(fmea_id=fmea_id, document_no='R6-ACCEPTANCE-FMEA', title='孔径加工风险分析（合成数据）',
        fmea_type='PFMEA', factory_id=line.factory_id, product_line_code=line.code, created_by=admin.user_id,
        graph_data={
            'wizardScope': {'wizard_completed': True},
            'nodes': [
                {'id': 'step', 'type': 'ProcessStep', 'name': '加工定位孔'},
                {'id': 'mode', 'type': 'FailureMode', 'name': '孔径超过 10.05 mm 上限'},
                {'id': 'rework', 'type': 'FailureEffect', 'name': '装配工位返工',
                 'severity': 4, 'severity_plant': 4, 'severity_customer': 3, 'severity_user': 2},
                {'id': 'loose', 'type': 'FailureEffect', 'name': '定位失效导致安全机构松脱',
                 'severity': 9, 'severity_plant': 4, 'severity_customer': 7, 'severity_user': 9},
                {'id': CAUSE, 'type': 'FailureCause', 'name': '定位销磨损，模拟量测孔径偏大', 'occurrence': 6},
                {'id': 'gauge', 'type': 'DetectionControl', 'name': '孔径通止规抽检', 'detection': 5},
                {'id': 'offset', 'type': 'FailureCause', 'name': '刀具补偿偏差（探测度待评）', 'occurrence': 3},
            ],
            'edges': [
                {'source': 'step', 'type': 'HAS_FAILURE_MODE', 'target': 'mode'},
                {'source': 'mode', 'type': 'EFFECT_OF', 'target': 'rework'},
                {'source': 'mode', 'type': 'EFFECT_OF', 'target': 'loose'},
                {'source': CAUSE, 'type': 'CAUSE_OF', 'target': 'mode'},
                {'source': CAUSE, 'type': 'DETECTED_BY', 'target': 'gauge'},
                {'source': 'offset', 'type': 'CAUSE_OF', 'target': 'mode'},
            ],
        })
    db.add(fmea)
    await db.flush()
    # Start the isolated synthetic report at D4. No root, verification, source
    # proof, candidate, task, or measure is seeded. Employees exercise all
    # Target R6 business transitions through their normal APIs.
    report = CAPAEightD(report_id=report_id, document_no='8D-R6-ACCEPTANCE',
        title='R6 共享验收 8D（合成数据）', status='D4_ROOT_CAUSE',
        d2_description='样件批次 LOT-SYN-R6，抽测 10 件中 2 件孔径超过 10.05 mm 的图纸上限。',
        d3_interim='已隔离模拟批次，登记复测结果并暂缓移交下一工序。',
        factory_id=line.factory_id, product_line_code=line.code, fmea_ref_id=fmea_id, fmea_node_id=CAUSE,
        created_by=users['demo-engineer'])
    db.add_all([report,
        AuditLog(table_name='capa_eightd', record_id=report_id, action='SEED_R6_ACCEPTANCE',
            operated_by=admin.user_id, factory_id=line.factory_id, changed_fields={'synthetic': True})])
    await db.flush()
    return admin, report, fmea_id, True


async def enroll(data, directory):
    from app.core.tenant_transaction import TenantBinding
    from app.database import tenant_async_session
    from app.models.agent_model_deployment import AgentModelDeployment
    from app.models.agent_plugin import AgentPluginInstallation
    from app.schemas.agent_plugin import PluginGrantCreate
    from app.services.agent_runtime import model_egress, plugin_registry
    from app.services.agent_runtime.deployment_profiles import PROFILES as CATALOG
    from app.services.agent_runtime.r5_executor import parse_controlled_pilot
    from app.services.agent_runtime.r6_acceptance_scope import CAUSE
    from sqlalchemy import select

    digest = issuance_digest(data)
    tenant = await prepare_tenant(data, digest=digest, first=bind_issuance(directory, digest))
    binding = TenantBinding(tenant.id, tenant.schema_name, tenant.generation, 'business')
    async with tenant_async_session(binding=binding) as db:
        admin, report, fmea_id, created = await prepare_fixture(db, tenant, data)
        coordinates = {'target_report_id': report.report_id, 'fmea_id': fmea_id, 'cause_node_id': CAUSE}
        result = {'tenant_slug': tenant.slug, 'report_id': str(report.report_id), 'fmea_id': str(fmea_id)}
        entries, pilots, installations = [], [], {}
        expiry = datetime.fromtimestamp(data['expires_at'], UTC)
        for profile, (label, version) in PROFILES.items():
            capabilities = sorted(CATALOG[profile].required)
            if created:
                installation, _ = await plugin_registry.register_plugin(db, admin, model_egress.R5_PLUGIN_KEY,
                    version, {'protocol_versions': ['1'], 'required_capabilities': capabilities})
            else:
                installation = (await db.scalars(select(AgentPluginInstallation).where(
                    AgentPluginInstallation.plugin_key == model_egress.R5_PLUGIN_KEY,
                    AgentPluginInstallation.plugin_version == version))).one()
            entry = policy_entry(data, binding, installation, profile)
            pilot = parse_controlled_pilot(entry)
            if pilot is None:
                raise PermissionError('R6 pinned executor unavailable')
            pilot.verify(binding, installation)
            entries.append(entry)
            pilots.append(pilot)
            installations[profile] = installation
            result[label+'_installation_id'] = str(installation.installation_id)
        db.info['r5_controlled_pilot'] = tuple(pilots)
        for profile, (label, version) in PROFILES.items():
            installation = installations[profile]
            name = f'R6 验收 Responses {label.upper()}'
            if created:
                for capability in sorted(CATALOG[profile].required):
                    scope = coordinates if capability in {
                        'capa.d4.fmea_input.masked.v1', 'capa.d4.root_cause_candidate.masked.v1'
                    } else None
                    await plugin_registry.create_plugin_grant(db, admin, installation.installation_id,
                        PluginGrantCreate(capability_id=capability, factory_ids=[report.factory_id],
                            product_line_codes=[report.product_line_code], object_ids=[report.report_id],
                            expires_at=expiry, enabled=True, derived_source_scope=scope))
                await plugin_registry.set_plugin_enabled(db, admin, installation.installation_id, True)
                model = await model_egress.register_deployment(db, admin, model_egress.DeploymentCreate(
                    name=name, version=version, **approved_recipient(data)), installation_id=installation.installation_id)
            else:
                deployment_id = (await db.scalars(select(AgentModelDeployment.deployment_id).where(
                    AgentModelDeployment.name == name, AgentModelDeployment.version == version))).one()
                model = await model_egress.deployment(db, deployment_id, installation_id=installation.installation_id)
            result[label+'_deployment_id'] = str(model.deployment_id)
        await db.commit()
    publish_policy(directory, entries)
    return result


def main():
    os.umask(0o077)
    try:
        from app.services.agent_runtime.trial_policy import _unique_keys

        raw = sys.stdin.buffer.read(8193)
        if not 0 < len(raw) <= 8192:
            raise ValueError('invalid R6 request size')
        data = checked_request(json.loads(raw, object_pairs_hook=_unique_keys), os.environ,
                               now=int(datetime.now(UTC).timestamp()))
        directory = os.open(PRIVATE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(directory)
            if (info.st_uid != os.getuid() or info.st_gid != os.getgid()
                    or stat.S_IMODE(info.st_mode) != 0o700):
                raise ValueError('invalid private R6 directory')
            with os.fdopen(open_private(directory, 'enroll.lock', os.O_CREAT | os.O_RDWR), 'rb+') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = asyncio.run(enroll(data, directory))
        finally:
            os.close(directory)
    except Exception:
        print('R6_ENROLLMENT_BLOCKED', file=sys.stderr)
        return 1
    print(json.dumps(result, separators=(',', ':')))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
