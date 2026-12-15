"""A controlled model approval stays tied to its own installation."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.tenant_transaction import TenantBinding
from app.services.agent_runtime import controlled_policies, model_egress, r5_executor

pytestmark = pytest.mark.ci_r5_native


def test_pair_is_atomic_and_each_model_retains_its_installation(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    policy = tmp_path / 'policies.json'
    policy.touch(mode=0o600)
    binding = TenantBinding(uuid4(), 'tenant_acceptance', 3, 'business')
    approval = r5_executor.ExecutorApproval(Path('/app/artifact.py'), 'a'*64, Path('/python'), 'b'*64, 'c'*64)
    monkeypatch.setattr(r5_executor.ExecutorApproval, 'verify', lambda self: None)
    d4 = r5_executor.ControlledPilot(approval, binding.tenant_id, binding.generation,
        uuid4(), 0, 'd4', 8000, datetime.now(UTC)+timedelta(hours=1), model_egress.D4_PROFILE)
    d5 = replace(d4, installation_id=uuid4(), profile=model_egress.R6_PROFILE, plugin_version='d5')
    parsed = {'d4': d4, 'd5': d5}
    monkeypatch.setattr(r5_executor, 'parse_controlled_pilot', parsed.get)
    policy.write_text('{"schema_version":4,"entries":["d4","d5"]}')
    options = dict(enabled=True, runtime_enabled=True, tenant_mode='dev')
    assert controlled_policies.load_controlled_policies(policy, **options) == (d4, d5)

    db = SimpleNamespace(info={'tenant_binding': binding, 'r5_controlled_pilot': (d4, d5)})
    d4_deployment = SimpleNamespace(executor_pins=model_egress._pins(d4))
    d5_deployment = SimpleNamespace(executor_pins=model_egress._pins(d5))
    assert controlled_policies.select_controlled_pilot(db) is None
    assert model_egress.deployment_pilot(db, d4_deployment, installation_id=d4.installation_id) == d4
    assert model_egress.deployment_pilot(db, d5_deployment, installation_id=d5.installation_id) == d5
    with pytest.raises(PermissionError):
        model_egress.deployment_pilot(db, d5_deployment, installation_id=d4.installation_id)
    db.info['tenant_binding'] = replace(binding, generation=binding.generation+1)
    assert controlled_policies.select_controlled_pilot(db, installation_id=d4.installation_id) is None

    for body in ('{"schema_version":4,"entries":["d4","d4"]}',
                 '{"schema_version":4,"entries":["d4","missing"]}'):
        policy.write_text(body)
        assert controlled_policies.load_controlled_policies(policy, **options) is None
    parsed['d5'] = replace(d5, tenant_id=uuid4())
    policy.write_text('{"schema_version":4,"entries":["d4","d5"]}')
    assert controlled_policies.load_controlled_policies(policy, **options) is None


@pytest.fixture
def source_declaration_case(monkeypatch):
    from app.services.agent_runtime import r6_acceptance_scope as acceptance

    lease = '1'*32
    slug = 'r6-' + lease
    monkeypatch.setenv('OPENQMS_R6_ACCEPTANCE_LEASE', lease)
    binding = TenantBinding(uuid4(), 'tenant_' + slug.replace('-', '_'), 1, 'business')
    approval = r5_executor.ExecutorApproval(Path('/app/artifact.py'), 'a'*64,
        Path('/python'), 'b'*64, 'c'*64, linux_runner_sha256='d'*64)
    d4 = r5_executor.ControlledPilot(approval, binding.tenant_id, binding.generation,
        uuid4(), 0, 'd4', 8000, datetime.now(UTC)+timedelta(hours=1), model_egress.D4_PROFILE)
    d5 = replace(d4, installation_id=uuid4(), profile=model_egress.R6_PROFILE, plugin_version='d5')
    report = SimpleNamespace(report_id=acceptance.fixture_id(slug, '8d'),
        fmea_ref_id=acceptance.fixture_id(slug, 'fmea'), factory_id=uuid4(),
        product_line_code='R6-ACCEPTANCE')
    source = {'fmea_id': str(report.fmea_ref_id), 'cause_node_id': acceptance.CAUSE}
    db = SimpleNamespace(info={'tenant_binding': binding, 'r5_controlled_pilot': (d4, d5)})
    return acceptance, db, (d4, d5), report, source


def test_nonlocal_declaration_needs_exact_lease_report_and_both_linux_policies(source_declaration_case):
    acceptance, db, (d4, d5), report, source = source_declaration_case
    assert acceptance.lease_pilots(db, report, source) == (d4, d5)
    assert acceptance.lease_pilots(db, SimpleNamespace(**(vars(report) | {'report_id': uuid4()})), source) is None
    assert acceptance.lease_pilots(db, report, dict(source, cause_node_id='other')) is None
    db.info['r5_controlled_pilot'] = (d4, replace(d5, approval=replace(d5.approval, linux_runner_sha256=None)))
    assert acceptance.lease_pilots(db, report, source) is None
    db.info['r5_controlled_pilot'] = d5
    assert acceptance.lease_pilots(db, report, source) is None


@pytest.mark.asyncio
async def test_nonlocal_declaration_rechecks_enabled_installations_and_exact_live_grants(
        source_declaration_case, monkeypatch):
    from contextlib import nullcontext

    acceptance, db, (d4, d5), report, source = source_declaration_case
    monkeypatch.setattr(r5_executor.ExecutorApproval, 'verify', lambda self: None)
    plugins = [SimpleNamespace(installation_id=pilot.installation_id, plugin_version=pilot.plugin_version,
                               credential_epoch=pilot.credential_epoch) for pilot in (d4, d5)]
    grant = SimpleNamespace(object_ids=[str(report.report_id)], factory_ids=[str(report.factory_id)],
                            product_line_codes=[report.product_line_code])

    async def allowed(rows):
        results = iter(rows)

        async def scalars(query):
            # The real service includes these predicates before matching ACL coordinates.
            assert 'enabled IS true' in str(query)
            return next(results)

        db.no_autoflush = nullcontext()
        db.scalars = scalars
        return await acceptance.source_declaration_deadline(db, report, source)

    assert await allowed([plugins, [grant], [grant]])
    assert not await allowed([plugins[:1]])
    assert not await allowed([plugins, [grant], []])
