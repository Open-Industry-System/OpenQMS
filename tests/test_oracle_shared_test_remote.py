import importlib
import importlib.util
from contextlib import nullcontext
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest


ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


remote = load('oracle-shared-test-remote')
Queue = load('shared-test-queue').Queue
receiver = load('oracle-deploy-receiver')


def identity(pr, head='a'):
    return {'pr': pr, 'head': head * 40, 'merge': 'b' * 40, 'plan': 'c' * 64}


def test_r6_chat_host_requires_current_lease_and_persisted_staff_writes(monkeypatch):
    slot = dict(identity(46), phase='testing', lease='d' * 32)
    now = 123
    grant = dict(pr=slot['pr'], head=slot['head'], sha=slot['merge'], plan=slot['plan'],
                 expires_at=now + 100, previous_lease='a' * 32)

    def private_file(path):
        assert path == remote.MODE / 'r6' / slot['lease'] / 'grant.json'
        return json.dumps(grant).encode()

    compose = Mock(side_effect=lambda args: (args, {}))
    monkeypatch.setattr(remote, 'verify_rollout', Mock(return_value=SimpleNamespace(compose_command=compose)))
    monkeypatch.setattr(remote, 'private_file', private_file)
    result = SimpleNamespace(returncode=0, stdout='')
    read_database = Mock(return_value=result)
    monkeypatch.setattr(remote.subprocess, 'run', read_database)
    report_id = load('pr-preview-acceptance').r6_report_id(slot['lease'])
    assert remote.r6_chat_evidence(None, slot, now) == {}
    args = compose.call_args.args[0]
    assert f'slug=r6-{slot["lease"]}' in args
    assert f'expected_schema=tenant_r6_{slot["lease"]}' in args
    assert f'report_id={report_id}' in args
    assert 'BEGIN READ ONLY' in read_database.call_args.kwargs['input']
    for stage in ('ready', 'confirmed', 'verified'):
        result.stdout = json.dumps(dict(stage=stage))
        assert remote.r6_chat_evidence(None, slot, now) == dict(stage=stage, report_id=report_id)
    calls = {stage: dict(attempt_id=str(uuid4()), delivered_id=str(uuid4())) for stage in ('d4', 'd5')}
    record = dict(completed_at=now, ids=[str(uuid4()) for _ in range(18)], egress=calls)
    result.stdout = json.dumps(record)
    evidence = remote.r6_chat_evidence(None, slot, now)
    assert set(evidence) == {'sha256', 'completed_at', 'report_id', 'model', 'protocol', 'egress'}
    assert evidence['report_id'] == report_id
    assert evidence['egress'] == calls
    assert (evidence['model'], evidence['protocol']) == ('gpt-6.1-terra', 'responses')
    assert remote.r6_chat_evidence(None, slot, now + 5) == evidence
    record['ids'][0] = str(uuid4())
    result.stdout = json.dumps(record)
    assert remote.r6_chat_evidence(None, slot, now)['sha256'] != evidence['sha256']
    for bad in (dict(stage='complete'), dict(record, completed_at=now+1), dict(record, egress={}),
                dict(record, ids=[]), dict(record, egress=dict(d4=calls['d4'], d5=calls['d4']))):
        result.stdout = json.dumps(bad)
        assert remote.r6_chat_evidence(None, slot, now) == {}
    result.stdout = json.dumps(record)
    read_database.reset_mock()
    assert not remote.r6_chat_evidence(None, dict(slot, phase='deploying'), now)
    assert not remote.r6_chat_evidence(None, dict(slot, merge='1' * 40), now)
    assert not remote.r6_chat_evidence(None, slot, grant['expires_at'])
    grant['previous_lease'] = slot['lease']
    assert not remote.r6_chat_evidence(None, slot, now)
    read_database.assert_not_called()


@pytest.fixture
def host(tmp_path, monkeypatch):
    db = tmp_path / 'queue.sqlite3'
    monkeypatch.setattr(remote, 'state_database', lambda: db)
    monkeypatch.setattr(remote, 'time', SimpleNamespace(time=lambda: 100))
    monkeypatch.setattr(remote, 'prune_preview_cache', Mock())
    monkeypatch.setattr(remote, 'shutil', SimpleNamespace(
        disk_usage=Mock(return_value=SimpleNamespace(free=6 << 30))))
    helper = load('oracle-preview')
    helper.mac_shared_profile = Mock(return_value=False)
    helper.ROUTES = tmp_path / 'routes'
    helper.ROUTES.mkdir()
    helper.active_prs = Mock(return_value=set())
    helper.run = Mock(return_value='')
    helper.validate = Mock()
    helper.reload = Mock()
    helper.cleanup = Mock(side_effect=lambda _: setattr(helper.active_prs, 'return_value', set()))
    base = tmp_path / 'projects'
    base.mkdir()
    release = Mock(spec=['verify', 'assert_images', 'assert_application_running'])
    preview = SimpleNamespace(
        helper=helper, BASE=base, PreviewRelease=Mock(return_value=release),
        prod=SimpleNamespace(regular=lambda path: path),
        shared_account_roles=Mock(return_value=['field_qe', 'manager']),
        shared_account_path=lambda lease: tmp_path / f'{lease}.json',
        remove_shared_accounts=Mock(side_effect=lambda lease: (tmp_path / f'{lease}.json').unlink(missing_ok=True)),
    )
    return preview, release


def run(host, action, **fields):
    return remote.run({'action': action, **fields}, host[0], Queue)


def stage_runtime(host, slot, sha=None):
    preview, release = host
    preview.helper.active_prs.return_value = {str(slot['pr'])}
    project = preview.BASE / f'pr-{slot["pr"]}'
    project.mkdir()
    (project / 'current-release.json').write_text(json.dumps({
        'sha': sha or slot['merge'], 'shared_lease': slot['lease'],
        'manifest': 'd' * 64, 'controller': 'e' * 64,
        'images': {'web': 'sha256:' + 'f' * 64, 'backend': 'sha256:' + '1' * 64},
    }))
    return release


def test_r6_signature_is_rechecked_in_host_release_lock(host, monkeypatch, tmp_path):
    eligible = [identity(46)]
    slot = run(host, 'tick', eligible=eligible)
    lease = slot['lease']
    stage_runtime(host, slot)
    ready = run(host, 'ready', lease=lease, eligible=eligible)
    proof = dict(sha256='e' * 64, report_id=str(uuid4()), completed_at=100)
    current = Mock(return_value={})
    monkeypatch.setattr(remote, 'r6_chat_evidence', current)
    monkeypatch.setattr(remote, 'MODE', tmp_path)
    grant = tmp_path / 'r6' / lease / 'grant.json'
    grant.parent.mkdir(parents=True)
    grant.touch()

    with pytest.raises(ValueError, match='require R6 chat evidence'):
        run(host, 'passed', lease=lease, eligible=eligible)
    with pytest.raises(ValueError, match='no longer matches'):
        run(host, 'r6-chat-passed', lease=lease, eligible=eligible, evidence=proof, proofs={})
    assert run(host, 'status')['phase'] == 'testing'
    current.return_value = dict(stage='verified', report_id=proof['report_id'])
    with pytest.raises(ValueError, match='no longer matches'):
        run(host, 'r6-chat-passed', lease=lease, eligible=eligible, evidence=current.return_value, proofs={})
    current.return_value = proof
    assert run(host, 'r6-chat-passed', lease=lease, eligible=eligible, evidence=proof, proofs={})['phase'] == 'releasing'
    assert current.call_args.args == (host[0], {key: val for key, val in ready.items() if key != 'test_roles'}, 100)


@pytest.mark.parametrize('mac, origin', [(False, remote.HOST), (True, remote.MAC_ORIGIN)])
def test_host_assigns_fixed_route_and_releases_before_next_pr(host, mac, origin):
    host[0].helper.mac_shared_profile.return_value = mac
    eligible = [identity(46), identity(45)]
    first = run(host, 'tick', eligible=eligible)
    assert first['pr'] == 45
    stage_runtime(host, first)
    ready = run(host, 'ready', lease=first['lease'], eligible=eligible)
    path = host[0].helper.ROUTES / 'shared-test.caddy'
    assert path.read_text().startswith(origin + ' {\n')
    assert 'openqms-pr-45-web:8080' in path.read_text()
    assert f'X-OpenQMS-Test-Version "{first["merge"]}"' in path.read_text()
    assert not (path.parent / 'pr-45.caddy').exists()
    assert ready['expires_at'] is None
    assert ready['test_roles'] == ['field_qe', 'manager']
    host[0].shared_account_roles.assert_called_once_with(45, first['merge'], first['lease'])
    assert run(host, 'ready', lease=first['lease'], eligible=eligible) == ready
    assert host[0].helper.reload.call_count == 1

    with pytest.raises(ValueError, match='stale'):
        run(host, 'release', lease='0' * 32)
    assert path.exists()
    assert run(host, 'passed', lease=first['lease'], eligible=eligible)['phase'] == 'releasing'
    assert run(host, 'tick', eligible=eligible)['pr'] == 45
    with pytest.raises(ValueError, match='not complete'):
        run(host, 'released', lease=first['lease'])
    run(host, 'release', lease=first['lease'])
    assert not path.exists()
    host[0].helper.cleanup.assert_called_once_with('45')
    assert run(host, 'tick', eligible=eligible)['phase'] == 'releasing'
    run(host, 'release', lease=first['lease'])  # Retriable after notice failure.
    run(host, 'released', lease=first['lease'])
    assert run(host, 'tick', eligible=eligible)['pr'] == 46


def test_bootstrap_preserves_existing_preview_and_unknown_fixed_route(host):
    helper = host[0].helper
    helper.active_prs.return_value = {'45'}
    with pytest.raises(ValueError, match='drained'):
        run(host, 'tick', eligible=[identity(46)])
    assert run(host, 'status') == {'phase': 'idle'}
    helper.active_prs.return_value = set()
    path = helper.ROUTES / 'shared-test.caddy'
    path.write_text('unrelated content')
    with pytest.raises(ValueError, match='unrelated'):
        run(host, 'tick', eligible=[identity(46)])
    assert path.read_text() == 'unrelated content'
    helper.cleanup.assert_not_called()
    helper.reload.assert_not_called()


def test_old_version_and_unrelated_inventory_cannot_be_published(host):
    eligible = [identity(45)]
    slot = run(host, 'tick', eligible=eligible)
    stage_runtime(host, slot, '0' * 40)
    with pytest.raises(ValueError, match='match shared-test version'):
        run(host, 'ready', lease=slot['lease'], eligible=eligible)
    with pytest.raises(ValueError, match='no longer eligible'):
        run(host, 'ready', lease=slot['lease'], eligible=[identity(45, 'd')])
    host[0].helper.active_prs.return_value = {'45', '46'}
    with pytest.raises(ValueError, match='not exclusive'):
        run(host, 'ready', lease=slot['lease'], eligible=eligible)
    assert run(host, 'status')['phase'] == 'deploying'
    host[0].helper.reload.assert_not_called()


def test_failed_cleanup_preserves_slot_across_retries(host):
    eligible = [identity(45), identity(46)]
    slot = run(host, 'tick', eligible=eligible)
    stage_runtime(host, slot)
    run(host, 'ready', lease=slot['lease'], eligible=eligible)
    run(host, 'passed', lease=slot['lease'], eligible=eligible)
    helper = host[0].helper
    helper.cleanup.side_effect = RuntimeError('cleanup failed')
    with pytest.raises(RuntimeError):
        run(host, 'release', lease=slot['lease'])
    assert run(host, 'tick', eligible=eligible)['phase'] == 'releasing'
    helper.cleanup.side_effect = lambda _: setattr(helper.active_prs, 'return_value', set())
    run(host, 'release', lease=slot['lease'])
    run(host, 'released', lease=slot['lease'])
    assert run(host, 'tick', eligible=eligible)['pr'] == 46


def preview_image(tag):
    return {
        'Id': 'sha256:' + remote.sha256(tag.encode()).hexdigest(),
        'RepoTags': [tag],
        'RepoDigests': [tag.split(':')[0] + '@sha256:' + '1' * 64],
        'Config': {'Labels': {'org.opencontainers.image.revision': tag.split(':')[1]}},
    }


@pytest.mark.parametrize('kinds', [('backend',), ('backend', 'web'), ('verify',), ('backend', 'web', 'verify')])
def test_failed_release_removes_only_built_images_and_allows_replay(host, kinds):
    slot = run(host, 'tick', eligible=[identity(77)])
    lease, merge = slot['lease'], slot['merge']
    run(host, 'deploy-failed', lease=lease)
    tags = [f'openqms-pr-77-{kind}:{merge}' for kind in kinds if kind != 'verify']
    if 'verify' in kinds:
        tags.append(f'openqms-r6-verify:{merge}')
    other = [f'openqms-pr-7-web:{merge}', 'openqms-pr-77-backend:' + 'a' * 40,
             'openqms-r6-verify:' + 'a' * 40, f'other/openqms-r6-verify:{merge}']
    images = other + tags

    def docker(command, resource, action, *args):
        assert command == 'docker'
        if (resource, action) == ('image', 'ls'):
            return '\n'.join(images)
        if (resource, action) == ('image', 'inspect'):
            assert list(args) == tags
            return json.dumps([preview_image(tag) for tag in tags])
        if (resource, action) == ('container', 'ls'):
            return ''
        assert (resource, action) == ('image', 'rm')
        flag, tag = args
        assert flag == '--no-prune'
        images.remove(tag)

    host[0].helper.run.side_effect = docker
    with pytest.raises(ValueError, match='cleanup is not complete'):
        run(host, 'released', lease=lease)
    run(host, 'release', lease=lease)
    run(host, 'release', lease=lease)
    assert images == other
    remote.prune_preview_cache.assert_not_called()
    assert run(host, 'released', lease=lease)['phase'] == 'idle'
    remote.prune_preview_cache.assert_called_once_with()


@pytest.mark.parametrize('reason', ['revision', 'missing', 'alias', 'container'])
@pytest.mark.parametrize('second', ['openqms-pr-77-web', 'openqms-r6-verify'])
def test_unsafe_second_image_preserves_both_tags_and_lease(host, reason, second):
    slot = run(host, 'tick', eligible=[identity(77)])
    lease, merge = slot['lease'], slot['merge']
    run(host, 'deploy-failed', lease=lease)
    tags = [f'openqms-pr-77-backend:{merge}', f'{second}:{merge}']
    images = [preview_image(tag) for tag in tags]
    if reason == 'revision':
        images[1]['Config']['Labels']['org.opencontainers.image.revision'] = '0' * 40
    if reason == 'missing':
        images[1]['Config']['Labels'].clear()
    if reason == 'alias':
        images[1]['RepoTags'].append('other:latest')
    docker = host[0].helper.run
    docker.side_effect = ['\n'.join(tags), json.dumps(images), '', 'stopped-container']
    with pytest.raises(ValueError, match='ownership mismatch|still in use'):
        run(host, 'release', lease=lease)
    assert not any('rm' in call.args for call in docker.call_args_list)
    remote.prune_preview_cache.assert_not_called()
    assert run(host, 'status')['phase'] == 'releasing'


def test_verification_image_with_foreign_digest_is_retained(host):
    slot = run(host, 'tick', eligible=[identity(77)])
    tag = f'openqms-r6-verify:{slot["merge"]}'
    image = preview_image(tag)
    image['RepoDigests'].append('other@sha256:' + '2' * 64)
    run(host, 'deploy-failed', lease=slot['lease'])
    host[0].helper.run.side_effect = [tag, json.dumps([image])]
    with pytest.raises(ValueError, match='unrelated references'):
        run(host, 'release', lease=slot['lease'])
    assert run(host, 'status')['phase'] == 'releasing'


def test_only_old_preview_cache_is_pruned(monkeypatch):
    prune = Mock()
    monkeypatch.setattr(remote.subprocess, 'run', prune)
    remote.prune_preview_cache()
    assert prune.call_args.args[0] == [
        'docker', 'buildx', 'prune', '--builder', 'openqms-preview-builder',
        '--filter', 'until=2h', '--force',
    ]
    assert prune.call_args.kwargs['check'] and prune.call_args.kwargs['timeout'] < 300


def test_disk_alerts_do_not_change_active_lease_or_prevent_release(host):
    eligible = [identity(90)]
    slot = run(host, 'tick', eligible=eligible)
    lease = slot['lease']
    stage_runtime(host, slot)
    assert run(host, 'status') == slot  # 6 GiB is the threshold.
    remote.shutil.disk_usage.return_value.free -= 1
    assert run(host, 'ready', lease=lease, eligible=eligible)['low_disk_mib'] == 6143
    remote.shutil.disk_usage.return_value.free = 0
    assert run(host, 'status')['low_disk_mib'] == 0
    assert run(host, 'tick', eligible=eligible)['lease'] == lease
    host[0].helper.cleanup.assert_not_called()
    remote.prune_preview_cache.assert_not_called()
    run(host, 'passed', lease=lease, eligible=eligible)
    remote.prune_preview_cache.side_effect = remote.subprocess.TimeoutExpired('buildx', 60)
    remote.shutil.disk_usage.side_effect = OSError('private host error')
    run(host, 'release', lease=lease)
    remote.prune_preview_cache.assert_not_called()
    result = run(host, 'released', lease=lease)
    remote.prune_preview_cache.assert_called_once_with()
    assert result['disk_check_failed'] and result['cache_prune_failed']
    assert result['phase'] == run(host, 'status')['phase'] == 'idle'


def test_disk_warning_reports_smallest_available_filesystem(monkeypatch, tmp_path):
    (tmp_path / 'docker').mkdir()
    monkeypatch.setattr(remote, 'Path', lambda _: tmp_path)
    sizes = {tmp_path: 10 << 30, tmp_path / 'docker': 3 << 30}
    monkeypatch.setattr(remote, 'shutil', SimpleNamespace(
        disk_usage=lambda path: SimpleNamespace(free=sizes[path])))
    assert remote.disk_report({'phase': 'idle'}) == {'phase': 'idle', 'low_disk_mib': 3072}


def test_current_deploying_lease_required_and_legacy_cleanup_rejected(host):
    eligible = [identity(45)]
    slot = run(host, 'tick', eligible=eligible)
    remote.require_deploying(Queue, '45', slot['merge'], slot['lease'])
    for pr, merge, lease in [
        ('46', slot['merge'], slot['lease']),
        ('45', '0' * 40, slot['lease']),
        ('45', slot['merge'], '0' * 32),
    ]:
        with pytest.raises(ValueError, match='not the current'):
            remote.require_deploying(Queue, pr, merge, lease)
    with pytest.raises(ValueError, match='active lease'):
        remote.guard_legacy_cleanup(Queue, '45')
    remote.guard_legacy_cleanup(Queue, '46')
    stage_runtime(host, slot)
    run(host, 'ready', lease=slot['lease'], eligible=eligible)
    with pytest.raises(ValueError, match='not the current'):
        remote.require_deploying(Queue, '45', slot['merge'], slot['lease'])


@pytest.mark.parametrize('payload', [
    b'', b' ' * (remote.REQUEST_LIMIT + 1),
    b'{"action":"status","action":"tick","eligible":[]}',
    b'{"action":"status","extra":true}',
    b'{"action":"release","lease":"../unsafe"}',
    b'{"action":[]}',
])
def test_host_request_is_bounded_and_strict(payload):
    with pytest.raises(ValueError):
        remote.read_request(io.BytesIO(payload))


def test_receiver_uses_exact_queue_lease_without_granting_route(monkeypatch, tmp_path):
    hash_args = f'{"a" * 40} {"b" * 64} {"c" * 64}'
    raw = f'preview leased {"d" * 32} rollout 45 {hash_args} {{}}'
    monkeypatch.setattr(receiver.sys, 'argv', ['receiver', 'preview', raw])
    monkeypatch.setattr(receiver, 'shared_mode', lambda: True)
    monkeypatch.setattr(receiver, 'shared_modules', lambda: (remote, Queue))
    monkeypatch.setattr(receiver, 'OPERATION', tmp_path / 'operation.lock')
    lease_required = Mock()
    authorize = Mock()
    dispatch = Mock()
    monkeypatch.setattr(receiver, 'require_lease', lease_required)
    monkeypatch.setattr(receiver, 'dispatch', dispatch)
    monkeypatch.setattr(remote, 'require_deploying', authorize)

    receiver.main()
    assert lease_required.call_args.args[0] == ['preview', '45', *hash_args.split(), 'd' * 32]
    authorize.assert_called_once_with(Queue, '45', 'a' * 40, 'd' * 32)
    assert dispatch.call_args.kwargs == {'shared_lease': 'd' * 32}
    monkeypatch.setattr(receiver.sys, 'argv', ['receiver', 'preview', f'preview rollout 45 {hash_args} {{}}'])
    with pytest.raises(ValueError, match='requires|require'):
        receiver.main()
    monkeypatch.setattr(receiver.sys, 'argv', ['receiver', 'production', 'preview queue'])
    with pytest.raises(ValueError, match='cross-role'):
        receiver.main()


def test_existing_legacy_release_is_not_reused_for_shared_slot(monkeypatch, tmp_path):
    preview = load('oracle-preview-remote')
    monkeypatch.setattr(preview, 'BASE', tmp_path)
    merge = 'a' * 40
    lease = 'd' * 32
    legacy = preview.PreviewRelease('45', merge, 'b' * 64, 'c' * 64)
    legacy.control.mkdir(parents=True)
    legacy_manifest = legacy.control / 'controller.sha256'
    legacy_manifest.write_text('legacy-controller')
    shared = preview.PreviewRelease('45', merge, 'b' * 64, 'e' * 64, shared_lease=lease)
    assert shared.root == legacy.project / 'shared-test' / lease / 'releases' / merge
    assert shared.project == legacy.project
    assert not shared.root.exists()
    assert legacy_manifest.read_text() == 'legacy-controller'

    monkeypatch.setattr(receiver, 'installed', lambda _: preview)
    stage = Mock()
    monkeypatch.setattr(receiver, 'stage', stage)
    receiver.dispatch('preview', '45', ['stage', merge, 'b' * 64, 'e' * 64], shared_lease=lease)
    _, factory, base = stage.call_args.args
    assert base / 'releases' / merge == shared.root
    assert factory(merge, 'b' * 64, 'e' * 64).root == shared.root

    (legacy.project / 'shared-test').symlink_to(tmp_path / 'outside')
    with pytest.raises(ValueError, match='unsafe preview release namespace'):
        receiver.dispatch('preview', '45', ['stage', merge, 'b' * 64, 'e' * 64], shared_lease=lease)
    assert stage.call_count == 1


def test_metadata_from_legacy_or_another_lease_cannot_activate_fixed_route(host):
    eligible = [identity(45)]
    slot = run(host, 'tick', eligible=eligible)
    stage_runtime(host, slot)
    preview, _ = host
    path = preview.BASE / 'pr-45' / 'current-release.json'
    metadata = json.loads(path.read_text())
    for stale in ({}, {'shared_lease': '0' * 32}):
        old = {key: value for key, value in metadata.items() if key != 'shared_lease'}
        path.write_text(json.dumps({**old, **stale}))
        with pytest.raises(ValueError, match='version and lease'):
            run(host, 'ready', lease=slot['lease'], eligible=eligible)
    preview.helper.reload.assert_not_called()


def test_shared_lease_cannot_be_released_with_issued_credentials_left_behind(host):
    eligible = [identity(45), identity(46)]
    first = run(host, 'tick', eligible=eligible)
    opened = host[0].shared_account_path(first['lease'])
    opened.write_text('placeholder')
    other = host[0].shared_account_path('f' * 32)
    other.write_text('another lease')
    run(host, 'deploy-failed', lease=first['lease'])
    with pytest.raises(ValueError, match='cleanup is not complete'):
        run(host, 'released', lease=first['lease'])
    run(host, 'release', lease=first['lease'])
    assert not opened.exists() and other.exists()
    assert run(host, 'released', lease=first['lease'])['phase'] == 'idle'
    assert run(host, 'tick', eligible=eligible)['pr'] == 46


def test_d4_evidence_is_lease_scoped_redacted_and_rechecked_at_signoff(host, monkeypatch):
    eligible = [identity(45), identity(46)]
    first = run(host, 'tick', eligible=eligible)
    stage_runtime(host, first)
    slot = run(host, 'ready', lease=first['lease'], eligible=eligible)
    lease = slot['lease']
    binding = {key: slot[key] for key in ('pr', 'head', 'merge', 'plan', 'lease')}
    binding.update(report_id='11111111-1111-4111-8111-111111111111', issued_at=100, expires_at=120)
    raw = dict(binding=binding, scenario='d4-deliver', operation='a' * 32,
               task_id='22222222-2222-4222-8222-222222222222',
               run_id='33333333-3333-4333-8333-333333333333',
               delivery_before=0, delivery_after=1, denial=None, completed_at=100)

    def read(path):
        assert path.parent.parent.name == lease
        if path.name != 'd4-deliver.json':
            raise FileNotFoundError
        return json.dumps(raw).encode()

    monkeypatch.setattr(remote, 'private_file', read)
    proofs = run(host, 'd4-evidence', lease=lease)
    assert set(proofs) == {'d4-deliver'}
    assert set(proofs['d4-deliver']) == {'sha256', 'completed_at', 'expires_at'}
    raw['binding']['head'] = 'd' * 40
    with pytest.raises(ValueError, match='active lease'):
        run(host, 'd4-passed', lease=lease, eligible=eligible, proofs=proofs)
    raw['binding']['head'] = slot['head']
    monkeypatch.setattr(remote, 'time', SimpleNamespace(time=lambda: 120))
    with pytest.raises(ValueError, match='active lease'):
        run(host, 'd4-passed', lease=lease, eligible=eligible, proofs=proofs)
    monkeypatch.setattr(remote, 'time', SimpleNamespace(time=lambda: 110))
    assert run(host, 'd4-passed', lease=lease, eligible=eligible, proofs=proofs)['phase'] == 'releasing'


def test_release_waits_for_only_the_current_d4_allocation(host, monkeypatch, tmp_path):
    monkeypatch.setattr(remote, 'MODE', tmp_path)
    eligible = [identity(45), identity(46)]
    first = run(host, 'tick', eligible=eligible)
    stage_runtime(host, first)
    lease = first['lease']
    run(host, 'ready', lease=lease, eligible=eligible)
    allocation = tmp_path / 'd4' / lease
    allocation.mkdir(parents=True)
    unrelated = allocation.parent / ('f' * 32)
    unrelated.mkdir()
    run(host, 'passed', lease=lease, eligible=eligible)
    with pytest.raises(ValueError, match='trusted cleanup'):
        run(host, 'release', lease=lease)
    with pytest.raises(ValueError, match='not complete'):
        run(host, 'released', lease=lease)
    assert run(host, 'tick', eligible=eligible)['pr'] == 45
    called = []

    def cleanup(active_lease):
        called.append(active_lease)
        assert active_lease == lease
        allocation.rmdir()

    monkeypatch.setattr(remote, 'cleanup_d4', cleanup)
    run(host, 'release', lease=lease)
    run(host, 'released', lease=lease)
    assert called == [lease]
    assert unrelated.is_dir()
    assert run(host, 'tick', eligible=eligible)['pr'] == 46


@pytest.mark.parametrize(('blocker', 'reason'), [
    (None, None),
    ('MainPID', 'still has runtime state'),
    ('ControlPID', 'still has runtime state'),
    ('ControlGroup', 'still has runtime state'),
    ('missing-journal', 'no receiver reclaim record'),
    ('doubted-journal', 'receiver_reclaim_unverified'),
    ('remaining-receiver', 'receiver remains after reclaim'),
])
def test_release_checks_failed_watchdog_and_native_reclaim(host, monkeypatch, tmp_path, blocker, reason):
    monkeypatch.syspath_prepend(str(ROOT / 'deploy' / 'd4-acceptance'))
    cleanup = importlib.import_module('cleanup')
    monkeypatch.setattr(remote, 'MODE', tmp_path)
    monkeypatch.setattr(cleanup, 'QUEUE_ROOT', tmp_path)
    monkeypatch.setattr(cleanup, 'RUN_ROOT', tmp_path / 'portals')
    monkeypatch.setattr(cleanup, 'root_private', Mock())
    monkeypatch.setattr(cleanup, 'trusted_directory', Mock())
    monkeypatch.setattr(cleanup, 'verify_bundle', Mock())
    monkeypatch.setattr(cleanup, 'socket_path_for', lambda lease: tmp_path / f'{lease}.sock')

    eligible = [identity(45), identity(46)]
    slot = run(host, 'tick', eligible=eligible)
    lease = slot['lease']
    stage_runtime(host, slot)
    run(host, 'ready', lease=lease, eligible=eligible)
    run(host, 'passed', lease=lease, eligible=eligible)
    allocation = tmp_path / 'd4' / lease
    allocation.mkdir(parents=True)
    runtime = cleanup.RuntimeLaunch(tmp_path / 'runtime', 'a' * 64, 'b' * 64, 'c' * 64)
    runtime.root.mkdir()
    journal = {'state': 'closed', 'closed_by': 'reclaim_verified', 'doubted': blocker == 'doubted-journal'}
    runtime.journal = Mock(return_value=None if blocker == 'missing-journal' else journal)
    runtime.deployment = Mock(return_value='pinned-image')
    runtime.remove_receiver = Mock()
    monkeypatch.setattr(cleanup, 'native_runtimes', lambda *_: (runtime,))

    watchdog = f'openqms-d4-watchdog-{runtime.nonce}.service'
    watchdog_state = {'ActiveState': 'failed', 'MainPID': '0', 'ControlPID': '0', 'ControlGroup': ''}
    if blocker in ('MainPID', 'ControlPID'):
        watchdog_state[blocker] = '123'
    if blocker == 'ControlGroup':
        watchdog_state[blocker] = f'/system.slice/{watchdog}'
    resets = []

    def command(executable, action, *args):
        assert executable == cleanup.SYSTEMCTL
        unit = args[-1]
        if action == 'stop':
            return ''  # systemd can succeed without clearing a failed state.
        if action == 'reset-failed':
            assert unit == watchdog
            runtime.remove_receiver.assert_called_once_with(journal, 'pinned-image')
            resets.append(unit)
            watchdog_state['ActiveState'] = 'inactive'
            return ''
        assert action == 'show'
        if args[0] == '--property=LoadState':
            return 'loaded'
        if args[0] == '--property=ActiveState':
            return watchdog_state['ActiveState'] if unit == watchdog else 'inactive'
        assert unit == watchdog and args[0] == '--property=ActiveState,MainPID,ControlPID,ControlGroup'
        return '\n'.join(f'{name}={value}' for name, value in watchdog_state.items())

    def objects(kind, label, _run):
        if label == f'{cleanup.NONCE_LABEL}={runtime.nonce}' and blocker == 'remaining-receiver':
            return [{'Id': 'd' * 64}]
        return []

    monkeypatch.setattr(cleanup, 'objects', objects)
    monkeypatch.setattr(remote, 'cleanup_d4', lambda active: cleanup.cleanup(active, run=command))
    if reason:
        with pytest.raises(RuntimeError, match=reason):
            run(host, 'release', lease=lease)
        with pytest.raises(ValueError, match='not complete'):
            run(host, 'released', lease=lease)
        assert run(host, 'tick', eligible=eligible)['phase'] == 'releasing'
        assert not resets and runtime.root.is_dir() and allocation.is_dir()
        return

    run(host, 'release', lease=lease)
    assert run(host, 'released', lease=lease)['phase'] == 'idle'
    assert run(host, 'tick', eligible=eligible)['pr'] == 46
    assert resets == [watchdog] and not runtime.root.exists() and not allocation.exists()


@pytest.mark.parametrize('roles', [
    {}, {'other': 'manager'}, {'d4-deliver': 'admin'}, {'d4-deliver': ['manager']},
    ['d4-deliver'], 'd4-deliver',
])
def test_prepare_d4_rejects_invalid_role_assignments(roles):
    raw = json.dumps({'action': 'prepare-d4', 'lease': 'a' * 32, 'roles': roles}).encode()
    with pytest.raises(ValueError, match='invalid D4 acceptance roles'):
        remote.read_request(io.BytesIO(raw))


def test_prepare_d4_rejects_a_caller_supplied_command_or_url():
    payload = {'action': 'prepare-d4', 'lease': 'a' * 32, 'roles': {'d4-revoke': 'manager'}}
    for field in ('url', 'command'):
        with pytest.raises(ValueError, match='invalid shared-test action fields'):
            remote.read_request(io.BytesIO(json.dumps({**payload, field: '/tmp/other'}).encode()))


@pytest.mark.parametrize('mac, url', [(True, remote.D4_MAC_URL), (False, remote.D4_ORACLE_URL)])
def test_receiver_prepares_d4_outside_queue_locks(host, mac, url, monkeypatch, tmp_path, capsys):
    host[0].helper.mac_shared_profile.return_value = mac
    eligible = [identity(45)]
    slot = run(host, 'tick', eligible=eligible)
    stage_runtime(host, slot)
    ready = run(host, 'ready', lease=slot['lease'], eligible=eligible)
    roles = {'d4-revoke': 'manager', 'd4-deliver': 'field_qe'}
    expected = dict(state='ready', url=url, expires_at=150, scenarios=sorted(roles))
    raw = json.dumps({'action': 'prepare-d4', 'lease': ready['lease'], 'roles': roles}).encode()
    monkeypatch.setattr(receiver.sys, 'argv', ['receiver', 'preview', 'preview queue'])
    monkeypatch.setattr(receiver.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(raw)))
    monkeypatch.setattr(receiver, 'LOCK', tmp_path / 'deployment.lock')
    monkeypatch.setattr(receiver, 'OPERATION', tmp_path / 'operation.lock')
    monkeypatch.setattr(receiver, 'installed', lambda kind: host[0])
    monkeypatch.setattr(receiver, 'shared_modules', lambda: (remote, Queue))
    monkeypatch.setattr(remote, 'enabled', lambda: True)
    monkeypatch.setattr(receiver.os, 'umask', Mock())

    def provider(lease, assignments, origin):
        # The provider must be able to acquire its own locks while running.
        with receiver.shared_locks():
            assert (lease, assignments, origin) == (ready['lease'], roles, url)
        return expected

    monkeypatch.setattr(remote, 'invoke_d4_preparer', provider)
    receiver.main()
    assert json.loads(capsys.readouterr().out) == expected
    assert run(host, 'status')['phase'] == 'testing'


def test_prepare_d4_checks_live_lease_and_authorized_roles(host, monkeypatch):
    eligible = [identity(45)]
    slot = run(host, 'tick', eligible=eligible)
    stage_runtime(host, slot)
    roles = {'d4-revoke': 'manager'}
    payload = {'action': 'prepare-d4', 'lease': slot['lease'], 'roles': roles}
    invoke = Mock()
    monkeypatch.setattr(remote, 'invoke_d4_preparer', invoke)

    with pytest.raises(ValueError, match='current testing lease'):
        remote.prepare_d4(payload, lambda: host[0], Queue, nullcontext)
    run(host, 'ready', lease=slot['lease'], eligible=eligible)
    with pytest.raises(ValueError, match='current testing lease'):
        remote.prepare_d4(dict(payload, lease='0' * 32), lambda: host[0], Queue, nullcontext)
    host[0].shared_account_roles.return_value = ['field_qe']
    assert remote.prepare_d4(payload, lambda: host[0], Queue, nullcontext) == {
        'state': 'blocked', 'reason': 'role-unavailable',
    }
    invoke.assert_not_called()


def test_prepare_d4_rejects_result_if_lease_changes(host, monkeypatch):
    eligible = [identity(45)]
    slot = run(host, 'tick', eligible=eligible)
    stage_runtime(host, slot)
    run(host, 'ready', lease=slot['lease'], eligible=eligible)

    def provider(lease, assignments, origin):
        run(host, 'passed', lease=lease, eligible=eligible)
        return dict(state='ready', url=origin, expires_at=150, scenarios=sorted(assignments))

    monkeypatch.setattr(remote, 'invoke_d4_preparer', provider)
    payload = {'action': 'prepare-d4', 'lease': slot['lease'], 'roles': {'d4-revoke': 'manager'}}
    with pytest.raises(ValueError, match='lease changed'):
        remote.prepare_d4(payload, lambda: host[0], Queue, nullcontext)


def test_unavailable_d4_provider_is_reported_without_invoking_it(host, monkeypatch):
    def missing(script):
        raise FileNotFoundError(script)

    monkeypatch.setattr(remote, 'trusted_script', missing)
    invoke = Mock()
    monkeypatch.setattr(remote.subprocess, 'run', invoke)
    result = remote.invoke_d4_preparer('a' * 32, {'d4-deliver': 'manager'}, remote.D4_MAC_URL)
    assert result == {'state': 'blocked', 'reason': 'provider-unavailable'}
    invoke.assert_not_called()


@pytest.mark.parametrize('fields', [
    {'expires_at': 100}, {'expires_at': 3701}, {'expires_at': True},
    {'url': remote.D4_ORACLE_URL}, {'url': 'https://untrusted.invalid/'},
    {'scenarios': ['d4-deliver', 'd4-revoke']}, {'scenarios': ['d4-deliver', 'd4-deliver']},
    {'secret': 'non-public-value'},
])
def test_prepare_d4_rejects_untrusted_or_stale_readiness_response(fields):
    roles = {'d4-deliver': 'field_qe'}
    ready = {'state': 'ready', 'url': remote.D4_MAC_URL, 'expires_at': 150, 'scenarios': sorted(roles)}
    raw = json.dumps({**ready, **fields}).encode()
    with pytest.raises(ValueError, match='invalid D4 readiness response'):
        remote.d4_preparation_result(raw, roles, remote.D4_MAC_URL, 100)


def test_d4_preparer_validates_and_keeps_blocker_details_private(host, monkeypatch):
    monkeypatch.setattr(remote, 'trusted_script', Mock())
    reason = {'state': 'blocked', 'reason': 'runtime-unavailable'}
    invoke = Mock(return_value=SimpleNamespace(stdout=json.dumps(reason).encode(), returncode=0))
    monkeypatch.setattr(remote.subprocess, 'run', invoke)
    lease, roles = 'a' * 32, {'d4-deliver': 'manager'}
    assert remote.invoke_d4_preparer(lease, roles, remote.D4_MAC_URL) == reason
    args, options = invoke.call_args
    assert args == (['/usr/bin/python3', '-E', '-s', '-B', str(remote.D4_PREPARE)],)
    assert json.loads(options['input']) == {'lease': lease, 'roles': roles}
    assert options['env'] == {} and options['stderr'] == remote.subprocess.DEVNULL
    invoke.return_value.stdout = b'{"state":"blocked","reason":"untrusted-value"}'
    assert remote.invoke_d4_preparer(lease, roles, remote.D4_MAC_URL) == {
        'state': 'blocked', 'reason': 'provider-failed',
    }


R6_PLAN = '''<!-- preview-test-plan:start -->
### 影响范围
同一报告上的根因分析与措施采纳。
### 验收步骤
| 编号 | 检查项 | 环境 | 角色 | 场景 | 操作步骤 | 预期结果 |
| --- | --- | --- | --- | --- | --- | --- |
| root | 根因分析 | shared | field_qe | r6-chat-d4 | 分析根因 | 确认正式根因 |
| measure | 措施采纳 | shared | field_qe | r6-chat-d5 | 生成措施 | 采纳正式措施 |
<!-- openqms-preview-checkpoint: root /capa -->
<!-- openqms-preview-checkpoint: measure /capa -->
### 权限与回归
未获授权时不能修改报告。
<!-- preview-test-plan:end -->'''


@pytest.fixture
def r6_host(host, monkeypatch, tmp_path):
    preview, release = host
    preview.r6 = load('oracle-r6-preview')
    preview.r6.end_lease = Mock()
    tenant = str(uuid4())
    preview.r6.check_policies = Mock(return_value={
        version: dict(tenant_id=tenant, tenant_generation=7, installation_id=str(uuid4()))
        for version in preview.r6.PROFILES.values()
    })
    # The local test workspace is not root-owned. Exercise actual writes and modes.
    monkeypatch.setattr(remote, 'MODE', tmp_path)
    monkeypatch.setattr(preview.r6, 'private_dir', Mock())
    monkeypatch.setattr(remote, 'private_file', lambda path: path.read_bytes())
    release.compose_command = Mock(side_effect=lambda args: (args, {}))
    return host


def test_r6_intent_requires_exact_deploying_lease_and_is_atomic(r6_host, tmp_path, monkeypatch):
    host = r6_host
    version = identity(46)
    slot = run(host, 'tick', eligible=[version])
    lease = slot['lease']
    marker = tmp_path / 'r6-required' / f'{lease}.json'
    request = dict(action='require-r6', lease=lease, eligible=[version])
    assert remote.read_request(io.BytesIO(json.dumps(request).encode())) == request
    with pytest.raises(ValueError, match='fields'):
        remote.read_request(io.BytesIO(json.dumps(dict(request, pins={})).encode()))
    for patch in (dict(lease='0' * 32), dict(eligible=[dict(version, head='e' * 40)]),
                  dict(eligible=[dict(version, plan='d' * 64)]), dict(eligible=[version, version])):
        with pytest.raises(ValueError):
            run(host, **{**request, **patch})
    assert not marker.exists()

    def interrupted(path, data):
        path.write_text(data[:10])
        raise OSError('write failed')

    with monkeypatch.context() as scoped:
        scoped.setattr(host[0].r6, 'write_private', interrupted)
        with pytest.raises(OSError, match='write failed'):
            run(host, **request)
        assert not marker.exists()
    assert run(host, **request) == {'staged': False}
    assert marker.parent.stat().st_mode & 0o777 == 0o700
    assert marker.stat().st_mode & 0o777 == 0o600
    assert json.loads(marker.read_text()) == dict(version, lease=lease)
    original = marker.stat()
    assert run(host, **request) == {'staged': False}
    assert marker.stat().st_ino == original.st_ino
    marker.write_text(json.dumps(dict(version, plan='d' * 64, lease=lease)))
    with pytest.raises(ValueError, match='requirement'):
        run(host, **request)
    assert json.loads(marker.read_text())['plan'] == 'd' * 64
    run(host, 'deploy-failed', lease=lease)
    with pytest.raises(ValueError, match='phase'):
        run(host, **request)
    with pytest.raises(ValueError, match='cleanup'):
        run(host, 'released', lease=lease)
    run(host, 'release', lease=lease)
    assert not marker.exists()


@pytest.mark.parametrize('failure', [
    None, 'interrupted', 'intent', 'build', 'no-grant', 'wrong-lease', 'mixed-grant', 'expired', 'no-role', 'no-report',
    'public-health', 'public-checkpoint', 'public-report', 'assistant', 'revoked', 'changed-head',
])
def test_r6_deployment_must_pass_local_and_public_checks_before_testing(
        r6_host, tmp_path, monkeypatch, failure):
    host = r6_host
    preview, _ = host
    runner = load('oracle-shared-test')
    acceptance = runner.ACCEPTANCE
    pr = dict(number=46, body=R6_PLAN)
    version = dict(identity(46), plan=acceptance['test_plan'](pr['body']))
    lease = run(host, 'tick', eligible=[version])['lease']
    marker = tmp_path / 'r6-required' / f'{lease}.json'
    route = preview.helper.ROUTES / 'shared-test.caddy'
    output = tmp_path / 'publication.json'
    report = acceptance['r6_report_id'](lease)
    actions = []
    published = None
    result = SimpleNamespace(returncode=0, stdout=json.dumps(dict(stage='ready')))

    def process(argv, **kwargs):
        # Only the database is available. No host notification service or token.
        assert argv[:3] == ['exec', '-T', 'db']
        return result

    monkeypatch.setattr(remote.subprocess, 'run', Mock(side_effect=process))
    monkeypatch.setitem(acceptance, 'publication', lambda *args, **kwargs: published)
    for name in ('deployment_notice', 'shared_test_released_notice', 'shared_test_ready_notice'):
        monkeypatch.setitem(acceptance, name, Mock())
    monkeypatch.setitem(acceptance, 'verified_acceptance', lambda *args: False)

    def request(payload):
        actions.append(payload['action'])
        if failure == 'intent' and payload['action'] == 'require-r6':
            return {}
        return run(host, **payload)

    def deploy(slot, run_id):
        assert run_id == 10
        assert json.loads(marker.read_text()) == dict(version, lease=lease)
        if failure == 'build':
            raise remote.subprocess.CalledProcessError(1, 'deploy')
        stage_runtime(host, slot)
        if failure == 'no-grant':
            return
        grant = dict(pr=46, head=version['head'], sha=version['merge'], plan=version['plan'],
                     lease=lease, expires_at=200)
        if failure == 'wrong-lease':
            grant['lease'] = 'e' * 32
        if failure == 'mixed-grant':
            grant['previous_lease'] = 'e' * 32
        if failure == 'expired':
            grant['expires_at'] = 100
        if failure == 'no-role':
            preview.shared_account_roles.return_value = ['manager']
        if failure == 'no-report':
            result.stdout = ''
        path = tmp_path / 'r6' / lease / 'grant.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(grant))

    def health(slot):
        assert route.exists()
        assert run(host, 'status')['phase'] == slot['phase']
        if failure == 'public-health':
            raise RuntimeError('wrong version')

    def probe(url, slot, **options):
        assert route.exists()
        assert run(host, 'status')['phase'] == slot['phase']
        if options.get('r6_report'):
            assert url == runner.shared_origin() + '/capa/' + report
            if failure == 'revoked':
                result.stdout = ''
            return failure != 'public-report'
        assert url == runner.shared_origin() + '/capa'
        return failure != 'public-checkpoint'

    def check_assistant(slot, report_id, installations_sha256):
        entries = preview.r6.check_policies.return_value
        ids = {version: entry['installation_id'] for version, entry in entries.items()}
        assert installations_sha256 == remote.sha256(json.dumps(ids, sort_keys=True).encode()).hexdigest()
        assert slot['phase'] == 'deploying' and slot['lease'] == lease
        assert report_id == report and route.exists()
        if failure == 'assistant':
            raise ValueError('model unavailable')

    assistant = Mock(side_effect=check_assistant)
    monkeypatch.setattr(runner, 'check_r6_assistant', assistant)
    monkeypatch.setattr(runner, 'published_endpoint', probe)

    def reconcile():
        def eligible():
            if failure == 'changed-head' and assistant.called:
                return [(dict(version, head='f' * 40), 11, pr)]
            return [(version, 10, pr)]

        runner.reconcile(SimpleNamespace(repo='owner/repo'), eligible,
                         request, deploy, health, output)

    if failure == 'interrupted':
        run(host, 'require-r6', lease=lease, eligible=[version])
        deploy(run(host, 'status'), 10)
        with pytest.raises(ValueError, match='staged route'):
            run(host, 'ready', lease=lease, eligible=[version])
        assert not route.exists()
        run(host, 'stage-r6', lease=lease, eligible=[version])
        assert route.exists() and run(host, 'status')['phase'] == 'deploying'
    elif failure:
        message = 'deployment failed' if failure in {'intent', 'build'} else 'R6 readiness failed'
        with pytest.raises(RuntimeError, match=message):
            reconcile()
        assert not output.exists() and not route.exists() and not marker.exists()
        if failure not in {'assistant', 'revoked', 'changed-head'}:
            assistant.assert_not_called()
        assert actions[-3:] == ['deploy-failed', 'release', 'released']
        assert run(host, 'status') == {'phase': 'idle'}
        if failure not in {'intent', 'build', 'no-grant'}:
            preview.r6.end_lease.assert_called_once_with(lease)
        assert run(host, 'tick', eligible=[version]) == {'phase': 'idle'}
        run(host, 'retry', release=version)
        assert run(host, 'tick', eligible=[version])['lease'] != lease
        return

    reconcile()
    assert actions[-3:] == ['require-r6', 'stage-r6', 'ready']
    argv = remote.subprocess.run.call_args.args[0]
    bindings = json.loads(next(v.split('=', 1)[1] for v in argv if v.startswith('bindings=')))
    entries = preview.r6.check_policies.return_value
    assert bindings == dict(tenant=entries['r6-d4-acceptance']['tenant_id'], generation=7,
                            installations={v: entry['installation_id'] for v, entry in entries.items()})
    assert run(host, 'status')['phase'] == 'testing'
    receipt = json.loads(output.read_text())
    assert receipt['acceptance_environment'] == dict(
        checkpoints=['measure', 'root'], r6_progress=dict(stage='ready', report_id=report))
    published = dict(id=10, shared_test=receipt)
    with pytest.raises(ValueError, match='phase'):
        run(host, 'require-r6', lease=lease, eligible=[version])
    output.unlink()
    actions.clear()
    reconcile()
    assert actions == ['status', 'tick', 'r6-chat-evidence']
    assert not output.exists()
    assert run(host, 'status')['lease'] == lease
    # Regular queue reconciliation republishes changed progress without a dispatch.
    result.stdout = json.dumps(dict(stage='confirmed'))
    reconcile()
    updated = json.loads(output.read_text())
    assert updated['queue_lease'] == lease
    assert updated['acceptance_environment']['r6_progress'] == dict(stage='confirmed', report_id=report)
    output.unlink()
    published = dict(id=11, shared_test=updated)
    result.stdout = ''
    reconcile()
    assert json.loads(output.read_text())['acceptance_environment'] == dict(checkpoints=['measure', 'root'])
    output.unlink()
    # Even with a lost receipt and missing evidence, do not reset a live report.
    published = None
    with pytest.raises(RuntimeError, match='R6 report'):
        reconcile()
    assert not output.exists()
    assert run(host, 'status')['lease'] == lease
    preview.helper.cleanup.assert_not_called()
    assistant.assert_called_once()
