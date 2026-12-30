import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import shutil

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHA = 'a' * 40
NEW = {'backend': 'sha256:' + 'b' * 64, 'web': 'sha256:' + 'c' * 64}
OLD = {'db': 'sha256:' + '1' * 64, 'backend': 'sha256:' + '2' * 64, 'graph-worker': 'sha256:' + '2' * 64, 'web': 'sha256:' + '3' * 64}


def module(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), ROOT / 'scripts' / (name + '.py'))
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


@pytest.fixture
def local_config(tmp_path):
    key = tmp_path / 'key'
    key.write_text('private fake key')
    key.chmod(0o600)
    known = tmp_path / 'known'
    known.write_text('host ssh-ed25519 fake')
    return dict(RELEASE_SHA=SHA, RELEASE_KIND='production',
                ORACLE_PRODUCTION_SSH_TUNNEL='ssh-prod.example.org', ORACLE_SSH_TARGET='openqms-deploy@oracle.example', ORACLE_SSH_KEY=str(key), ORACLE_KNOWN_HOSTS=str(known), ORACLE_REVALIDATE_CMD='exit 0')


@pytest.mark.parametrize('field,value', [('RELEASE_SHA', '../unsafe'), ('RELEASE_KIND', 'unknown'), ('ORACLE_SSH_TARGET', 'ubuntu@oracle.example'), ('ORACLE_SSH_TARGET', 'openqms-deploy@host;id'), ('DATABASE_URL', 'production-secret'), ('TEST_DATABASE_URL', 'shared-test'), ('ORACLE_REVALIDATE_CMD', '')])
def test_invalid_config_fails_before_external_command(local_config, field, value):
    local_config[field] = value
    with pytest.raises(ValueError):
        module('deploy-oracle-release').validate(local_config)


def test_failed_revalidation_never_executes_source_or_ssh(tmp_path, local_config):
    calls = tmp_path / 'calls'
    local_config['ORACLE_REVALIDATE_CMD'] = f'printf denied > {calls}; exit 1'
    env = dict(os.environ, **local_config)
    env.pop('DATABASE_URL', None)
    env.pop('TEST_DATABASE_URL', None)
    result = subprocess.run([str(ROOT / 'scripts/deploy-oracle-release.sh')], env=env, capture_output=True, text=True)
    assert result.returncode == 1
    assert calls.read_text() == 'denied'
    assert result.stderr.strip() == 'Oracle release stopped at runner initial CI revalidation'
    assert 'private fake key' not in result.stdout + result.stderr


@pytest.mark.parametrize(('operation', 'stage'), [
    ('materialize', 'source archive verification'),
    ('pack_release', 'release archive packaging'),
])
def test_archive_failure_reports_safe_stage_before_runner_setup(local_config, monkeypatch, operation, stage):
    local = module('deploy-oracle-release')
    local_config['RELEASE_SHA'] = subprocess.check_output(
        ['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    monkeypatch.setattr(local, 'validate', lambda _: local_config.copy())
    monkeypatch.setattr(local, 'revalidate', lambda _: None)

    def fail(*args):
        raise ValueError('sensitive synthetic archive error')

    original_run = local.run

    def run(argv, **kwargs):
        assert not any(arg in {'venv', 'pip'} for arg in argv)
        assert argv[0] not in {'docker', 'ssh'}
        return original_run(argv, **kwargs)

    monkeypatch.setattr(local, operation, fail)
    monkeypatch.setattr(local, 'run', run)
    monkeypatch.setattr(local, 'wait_for_lease', lambda _: pytest.fail('must not reach the host'))
    with pytest.raises(local.RunnerStepError) as raised:
        local.deploy()
    assert str(raised.value) == f'Oracle release stopped at runner {stage}'
    assert raised.value.__suppress_context__


def test_pre_host_failure_keeps_safe_stage_when_test_cleanup_also_fails(local_config, monkeypatch, capsys):
    local = module('deploy-oracle-release')
    local_config['RELEASE_SHA'] = subprocess.check_output(
        ['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    monkeypatch.setattr(local, 'validate', lambda _: local_config.copy())
    monkeypatch.setattr(local, 'revalidate', lambda _: None)
    monkeypatch.setattr(local, 'prepare_release_python', lambda private: 'isolated-python')

    def fail(*args):
        raise RuntimeError('sensitive synthetic subprocess output')

    monkeypatch.setattr(local, 'create_test_database', fail)
    monkeypatch.setattr(local, 'cleanup_test', fail)
    monkeypatch.setattr(local, 'wait_for_lease', lambda _: pytest.fail('must not reach the host'))
    with pytest.raises(local.RunnerStepError) as raised:
        local.deploy()
    assert str(raised.value) == 'Oracle release stopped at runner isolated test database preparation'
    assert raised.value.__suppress_context__
    assert capsys.readouterr().err == 'Oracle release stopped at runner isolated test database cleanup (secondary failure)\n'


def test_temporary_release_runner_imports_trusted_virtualenv_dependency(local_config, monkeypatch):
    """Exercise deploy's actual runner setup with a real, network-free venv."""
    import types
    local = module('deploy-oracle-release')
    config = dict(local_config, RELEASE_SHA=subprocess.check_output(
        ['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip())
    monkeypatch.setattr(local, 'validate', lambda env: config.copy())
    monkeypatch.setattr(local, 'revalidate', lambda context: None)
    monkeypatch.setattr(local, 'create_test_database', lambda context, private: context.update(
        test_url='postgresql://test-only', resource=str(private / 'test-resource.json')))
    monkeypatch.setattr(local, 'cleanup_test', lambda context: None)
    lease = types.SimpleNamespace(stdin=types.SimpleNamespace(close=lambda: None), wait=lambda **kwargs: 0)
    monkeypatch.setattr(local, 'acquire_lease', lambda context: lease)
    monkeypatch.setattr(local, 'remote', lambda context, action, **kwargs: json.dumps(
        NEW if action == 'build' else {
            'POSTGRES_USER': 'test', 'POSTGRES_PASSWORD': 'fake', 'POSTGRES_DB': 'test'
        }).encode())

    def tunnel(argv, **kwargs):
        if argv[0] == 'git':
            return subprocess.Popen(argv, **kwargs)
        Path(argv[argv.index('-S') + 1]).touch()
        return types.SimpleNamespace(poll=lambda: None, terminate=lambda: None, wait=lambda **kwargs: 0)

    # Simulate the tunnel and BuildKit export, but run the venv and imports.
    monkeypatch.setenv('GH_TOKEN', 'synthetic-token')
    monkeypatch.setenv('ORACLE_SSH_KEY', local_config['ORACLE_SSH_KEY'])
    monkeypatch.setenv('PIP_INDEX_URL', 'https://unexpected.invalid')
    monkeypatch.setattr(local, 'subprocess', types.SimpleNamespace(
        Popen=tunnel, run=subprocess.run, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
        TimeoutExpired=subprocess.TimeoutExpired))
    original_run = local.run

    class RunnerObserved(Exception):
        pass

    def run(argv, **kwargs):
        assert 'pip' not in argv
        if argv[0] == 'python3.11' or argv[:3] == ['docker', 'buildx', 'build'] or '-I' in argv:
            assert set(kwargs['env']) == {'PATH', 'HOME'}
            assert not list(Path(kwargs['env']['HOME']).iterdir())
            assert {p.name for p in kwargs['cwd'].iterdir()} == {'Dockerfile', 'requirements.lock'}
            for source in kwargs['cwd'].iterdir():
                assert source.read_bytes() == (ROOT / 'backend' / source.name).read_bytes()
        if argv[0] == 'python3.11':
            assert argv[1:-1] == ['-I', '-m', 'venv', '--without-pip']
            return original_run([sys.executable, *argv[1:]], **kwargs)
        if argv[:3] == ['docker', 'buildx', 'build']:
            assert argv[3:7] == ['--target', 'release-dependencies', '--build-arg',
                                 'PIP_INDEX_URL=https://pypi.org/simple']
            assert argv[-1] == '.' and argv[-3] == '--output'
            dest = Path(argv[-2].removeprefix('type=local,dest='))
            assert dest.parts[-3:] == ('lib', 'python3.11', 'site-packages')
            site = dest.parents[1] / f'python{sys.version_info.major}.{sys.version_info.minor}' / 'site-packages'
            for module_name in ('alembic', 'asyncpg', 'psycopg', 'sqlalchemy', 'openqms_release_dependency_probe'):
                (site / (module_name + '.py')).write_text('VALUE = 42\n')
            return b''
        if argv[0] == 'make':
            runner = Path(argv[argv.index('-C') + 1])
            result = subprocess.run([str(runner / 'backend/.venv/bin/python'), '-c',
                'from openqms_release_dependency_probe import VALUE; assert VALUE == 42'],
                capture_output=True, text=True)
            assert result.returncode == 0, result.stderr
            raise RunnerObserved
        return original_run(argv, **kwargs)

    local.run = run
    with pytest.raises(RunnerObserved):
        local.deploy()


@pytest.mark.parametrize('raw', ['id', 'stage ../x x y', f'rollout {SHA} ' + 'b'*64 + ' ' + 'c'*64, f'verify {SHA} ' + 'b'*64 + ' ' + 'c'*64 + ' extra', f'build {SHA} ' + 'b'*64 + ' ' + 'c'*64 + '; id'])
def test_forced_receiver_rejects_extra_commands_before_controller_load(raw):
    result = subprocess.run([sys.executable, str(ROOT / 'scripts/oracle-deploy-receiver.py'), raw], capture_output=True, text=True)
    assert result.returncode == 1
    assert result.stderr.strip() == 'production deployment rejected'


@pytest.fixture
def host(tmp_path, monkeypatch):
    helper = module('oracle-production-remote')
    base = tmp_path / 'openqms'
    root = base / 'releases' / SHA
    source, control = root / 'source', root / 'control'
    source.mkdir(parents=True)
    (control / 'scripts').mkdir(parents=True)
    (control / 'deploy').mkdir()
    (source / 'README.md').write_text('immutable code\n')
    (source / '.release-sha').write_text(SHA + '\n')
    manifest = f"100644 {hashlib.sha256((source / 'README.md').read_bytes()).hexdigest()}  README.md\n"
    (source / '.release-manifest').write_text(manifest)
    (source / 'README.md').chmod(0o644)
    shutil.copyfile(ROOT / 'scripts/check-release-tree.py', control / 'scripts/check-release-tree.py')
    for path in ('docker-compose.prod.yml', 'docker-compose.postgres.yml', 'deploy/preview-edge.override.yml', 'deploy/production-edge-Caddyfile'):
        (control / path).write_text('trusted runtime template\n')
    controller = ''.join(f'{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(control)}\n' for p in sorted(control.rglob('*')) if p.is_file())
    (control / 'controller.sha256').write_text(controller)
    values = dict(POSTGRES_USER='qms', POSTGRES_DB='qms', POSTGRES_PASSWORD='f'*48, SECRET_KEY='e'*96, TENANT_MODE='single', E2E_MODE='false')
    for key in "SITE_ADDRESS TAILSCALE_IP NEO4J_USER NEO4J_URI NEO4J_DATABASE ACCESS_TOKEN_EXPIRE_MINUTES REFRESH_TOKEN_EXPIRE_DAYS GRAPH_REPOSITORY VITE_PUBLIC_DEMO_ENABLED VITE_PUBLIC_DEMO_USERNAME VITE_PUBLIC_DEMO_PASSWORD".split():
        values[key] = 'configured'
    values['GRAPH_REPOSITORY'] = 'neo4j'
    values['ALGORITHM'] = 'HS256'
    values['REDIS_PASSWORD'] = values['NEO4J_PASSWORD'] = 'd' * 48
    values['REDIS_URL'] = 'redis://:' + values['REDIS_PASSWORD'] + '@redis:6379/0'
    for key in "LLM_PROVIDER LLM_API_KEY LLM_MODEL LLM_BASE_URL EMBEDDING_PROVIDER EMBEDDING_API_KEY EMBEDDING_MODEL EMBEDDING_BASE_URL".split():
        values[key] = ''
    values['DATABASE_URL'] = f"postgresql+asyncpg://qms:{'f'*48}@db:5432/qms"
    (base / '.env.production').write_text(''.join(f'{k}={v}\n' for k,v in values.items()))
    (base / '.env.production').chmod(0o600)
    monkeypatch.setattr(helper, 'BASE', base)
    monkeypatch.setattr(helper, 'APP', base)
    fake = tmp_path / 'bin'
    fake.mkdir()
    log = tmp_path / 'docker-calls.jsonl'
    state = tmp_path / 'state.json'
    state.write_text(json.dumps({'runtime': OLD, 'fail_up': False}))
    program = '''#!/usr/bin/env python3
import sys,json,os
from pathlib import Path
args=sys.argv[1:]
log=Path(LOG)
with log.open('a') as f:f.write(json.dumps({'args':args,'env':{k:v for k,v in os.environ.items() if k.startswith('COMPOSE') or k=='DATABASE_URL'}})+'\\n')
p=Path(STATE);state=json.loads(p.read_text())
if args[:2]==['image','inspect']:
 service='backend' if args[2].startswith('openqms-backend') else 'web'
 print(json.dumps([{'Id':NEW[service],'Config':{'Labels':{'org.opencontainers.image.revision':SHA}}}]))
elif args[0]=='inspect':
 if args[1].startswith('openqms-operation-'):sys.exit(1)
 service=args[1].removeprefix('openqms-').removesuffix('-1')
 print(json.dumps([{'Image':state['runtime'][service],'Config':{'Labels':{'com.docker.compose.project':'openqms','com.docker.compose.service':service}},'State':{'Running':True}}]))
elif args[0]=='compose':
 if 'up' in args:
  if state['fail_up']:
   state['fail_up']=False;p.write_text(json.dumps(state));sys.exit(1)
  if any(a.endswith('rollback-images.json') for a in args):
   state['runtime']={key:OLD[key] for key in state['runtime']}
  else:
   for name in state['runtime']:
    if name in args:state['runtime'][name]=NEW['backend' if name=='graph-worker' else name]
  p.write_text(json.dumps(state))
elif args[0]=='run':pass
else:sys.exit(2)
'''
    program = program.replace('LOG', repr(str(log))).replace('STATE', repr(str(state)))
    program = program.replace("args=sys.argv[1:]", f"args=sys.argv[1:]\nNEW={NEW!r}\nOLD={OLD!r}\nSHA={SHA!r}")
    docker = fake / 'docker'
    docker.write_text(program)
    docker.chmod(0o755)
    monkeypatch.setenv('PATH', str(fake) + os.pathsep + os.environ['PATH'])
    release = helper.Release(SHA, hashlib.sha256(manifest.encode()).hexdigest(), hashlib.sha256(controller.encode()).hexdigest())
    return helper, release, source, control, log, state


def test_remote_tamper_blocks_every_compose_action(host):
    helper, release, source, control, log, state = host
    (source / 'README.md').write_text('changed source')
    with pytest.raises(RuntimeError):
        release.compose('up', '-d', 'backend')
    assert not log.exists()


def test_remote_controller_tamper_blocks_execution(host):
    _, release, source, control, log, state = host
    (control / 'docker-compose.prod.yml').write_text('changed commands')
    with pytest.raises(ValueError, match='controller file changed'):
        release.compose('build')
    assert not log.exists()


def test_remote_image_retag_blocks_rollout(host):
    _, release, source, control, log, state = host
    with pytest.raises(ValueError, match='identity changed'):
        release.rollout({'backend': OLD['backend'], 'web': OLD['web']})
    calls = [json.loads(line)['args'] for line in log.read_text().splitlines()]
    assert all(args[0] != 'compose' for args in calls)


def test_failed_rollout_restores_pinned_prior_images_without_publishing_pointer(host, monkeypatch):
    _, release, source, control, log, state = host
    (release.root / 'previous-runtime.json').write_text(json.dumps({'previous_images': OLD}))
    state.write_text(json.dumps({'runtime': OLD, 'fail_up': True}))
    monkeypatch.setenv('COMPOSE_FILE', '/hostile.yml')
    monkeypatch.setenv('DATABASE_URL', 'secret-ambient')
    with pytest.raises(RuntimeError, match='prior application images restored'):
        release.rollout(NEW)
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    compose = [call for call in calls if call['args'][0] == 'compose']
    assert len(compose) == 2
    assert compose[0]['env'] == compose[1]['env'] == {}
    rollback = json.loads((release.root / 'rollback-images.json').read_text())
    assert rollback['services']['backend']['image'] == OLD['backend']
    assert rollback['services']['web']['image'] == OLD['web']
    assert not (release.root.parents[1] / 'current-release').exists()
    assert json.loads(state.read_text())['runtime'] == OLD


def test_success_checks_live_images_before_atomic_current_pointer(host):
    _, release, source, control, log, state = host
    (release.root / 'previous-runtime.json').write_text(json.dumps({'previous_images': OLD}))
    release.rollout(NEW)
    assert (release.root.parents[1] / 'current-release').resolve() == release.root
    args = [json.loads(line)['args'] for line in log.read_text().splitlines()]
    assert any('preview-edge.override.yml' in part for call in args for part in call)

@pytest.mark.parametrize('mutation', ['unknown_key', 'missing_redis', 'placeholder_algorithm', 'wrong_redis_secret', 'direct_ai'])
def test_production_env_contract_rejects_unsafe_compose_inputs(host, mutation):
    _, release, source, control, log, state = host
    envfile = release.root.parents[1] / '.env.production'
    text = envfile.read_text()
    if mutation == 'unknown_key': text += 'COMPOSE_FILE=/hostile.yml\n'
    elif mutation == 'missing_redis': text = '\n'.join(line for line in text.splitlines() if not line.startswith('REDIS_PASSWORD=')) + '\n'
    elif mutation == 'direct_ai': text = text.replace('EMBEDDING_API_KEY=', 'EMBEDDING_API_KEY=must-stay-off-app')
    elif mutation == 'placeholder_algorithm': text = text.replace('ALGORITHM=HS256', 'ALGORITHM=none')
    else: text = text.replace('REDIS_URL=redis://:', 'REDIS_URL=redis://:wrong')
    envfile.write_text(text)
    with pytest.raises(ValueError):
        release.compose('up', '-d', 'backend')
    assert not log.exists()


@pytest.mark.parametrize('value', [None, 'false', 'true', '', '1', 'TRUE'])
def test_analytics_opt_in_uses_only_validated_production_file(host, monkeypatch, value):
    helper, release, *_ = host
    envfile = helper.APP / '.env.production'
    if value is not None:
        envfile.write_text(envfile.read_text() + f'VITE_A7S_ENABLED={value}\n')
    monkeypatch.setenv('VITE_A7S_ENABLED', 'true')
    if value not in (None, 'false', 'true'):
        with pytest.raises(ValueError, match='invalid VITE_A7S_ENABLED'):
            helper.settings()
        return
    assert helper.settings().get('VITE_A7S_ENABLED') == value
    calls = []
    monkeypatch.setattr(helper, 'run', lambda argv, **kwargs: calls.append((argv, kwargs)))
    release.compose('config')
    argv, options = calls[-1]
    assert argv[argv.index('--env-file') + 1] == str(envfile)
    assert 'VITE_A7S_ENABLED' not in options['env']


def test_receiver_protocol_scopes_preview_initialization_and_ids():
    receiver = module('oracle-deploy-receiver')
    hashes = ' ' + 'b' * 64 + ' ' + 'c' * 64
    assert receiver.command(f'preview initialize 17 {SHA}{hashes} {{}}') == ('preview', '17', ['initialize', SHA, 'b' * 64, 'c' * 64, '{}'])
    with pytest.raises(ValueError):
        receiver.command(f'production initialize {SHA}{hashes} {{}}')
    with pytest.raises(ValueError):
        receiver.command(f'preview build 017 {SHA}{hashes}')


def test_persistent_host_lease_matches_identity_and_dies_with_channel(tmp_path):
    receiver = module('oracle-deploy-receiver')
    receiver.LOCK, receiver.LEASE = tmp_path / 'lock', tmp_path / 'lease'
    identity = ['preview', '17', SHA, 'b' * 64, 'c' * 64]
    script = tmp_path / 'holder.py'
    script.write_text(f'''import importlib.util
from pathlib import Path
spec=importlib.util.spec_from_file_location('receiver',{str(ROOT / 'scripts/oracle-deploy-receiver.py')!r})
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
m.LOCK=Path({str(receiver.LOCK)!r});m.LEASE=Path({str(receiver.LEASE)!r})
m.hold_lock({identity!r})
''')
    process = subprocess.Popen([sys.executable, str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert process.stdout.readline() == b'locked\n'
        receiver.require_lease(identity)
        with pytest.raises(ValueError, match='identity differs'):
            receiver.require_lease(['production', None, SHA, 'b' * 64, 'c' * 64])
        with pytest.raises(BlockingIOError):
            receiver.hold_lock(identity)
    finally:
        process.stdin.close()
        assert process.wait(timeout=5) == 0
    assert not receiver.LEASE.exists()
    with pytest.raises(ValueError, match='active deployment lease required'):
        receiver.require_lease(identity)


def test_shared_preview_config_requires_pr_and_pins_known_hosts(local_config):
    local = module('deploy-oracle-release')
    local_config['RELEASE_KIND'] = 'preview'
    with pytest.raises(ValueError):
        local.validate(local_config)
    local_config['PREVIEW_PR'] = '17'
    context = local.validate(local_config)
    assert context['PREVIEW_PR'] == '17'
    args = local.ssh_args(context)
    assert 'StrictHostKeyChecking=yes' in args
    assert 'UserKnownHostsFile=' + context['ORACLE_KNOWN_HOSTS'] in args
    assert not any(arg.startswith('ProxyCommand=') for arg in args)
    assert '-tt' not in args


def test_production_ssh_uses_tunnel_with_existing_host_pin(local_config):
    local = module('deploy-oracle-release')
    context = local.validate(local_config)
    assert context['ORACLE_SSH_TARGET'] == local_config['ORACLE_SSH_TARGET']
    args = local.ssh_args(context)
    assert [a for a in args if a.startswith('ProxyCommand=')] == [
        'ProxyCommand=/usr/local/bin/cloudflared access ssh --hostname ssh-prod.example.org']
    assert 'StrictHostKeyChecking=yes' in args
    assert 'UserKnownHostsFile=' + local_config['ORACLE_KNOWN_HOSTS'] in args
    del context['ORACLE_PRODUCTION_SSH_TUNNEL']
    with pytest.raises(KeyError):
        local.ssh_args(context)


@pytest.mark.parametrize('host', ['', '127.0.0.1', '-o.example.org', 'ssh.example.org;id',
                                  'ssh.example.org --url x', 'ssh-test-openqms.smartindustry.world'])
def test_production_rejects_missing_or_unsafe_tunnel(local_config, host):
    with pytest.raises(ValueError, match='production SSH tunnel'):
        module('deploy-oracle-release').validate(dict(local_config, ORACLE_PRODUCTION_SSH_TUNNEL=host))


def test_cloudflare_proxy_is_only_for_pinned_mac_preview(local_config):
    local = module('deploy-oracle-release')
    config = dict(local_config, RELEASE_KIND='preview', PREVIEW_PR='17',
                  ORACLE_PREVIEW_SSH_TRANSPORT='cloudflare',
                  ORACLE_SSH_TARGET='openqms-deploy@ssh-test-openqms.smartindustry.world')
    args = local.ssh_args(local.validate(config))
    assert 'ProxyCommand=/usr/local/bin/cloudflared access ssh --hostname ssh-test-openqms.smartindustry.world' in args
    assert 'UserKnownHostsFile=' + config['ORACLE_KNOWN_HOSTS'] in args
    assert 'StrictHostKeyChecking=yes' in args
    for wrong in ({'RELEASE_KIND': 'production'}, {'ORACLE_SSH_TARGET': local_config['ORACLE_SSH_TARGET']},
                  {'ORACLE_PREVIEW_SSH_TRANSPORT': '/tmp/untrusted-command'}):
        with pytest.raises(ValueError, match='dedicated Mac preview target'):
            local.validate(dict(config, **wrong))


def test_checks_env_removes_target_and_provider_secrets_and_ambient_ci_identity(local_config, monkeypatch):
    local = module('deploy-oracle-release')
    monkeypatch.setenv('DATABASE_URL', 'production-secret')
    monkeypatch.setenv('ORACLE_SSH_KEY', '/production/key')
    monkeypatch.setenv('LLM_API_KEY', 'provider-secret')
    monkeypatch.setenv('GITHUB_RUN_ID', 'ambient')
    monkeypatch.setenv('PGSERVICE', 'ambient-db-service')
    context = {'test_url': 'postgresql+asyncpg://test:temp@127.0.0.1:15400/qms_test', 'resource': '/private/resource', 'python': '/private/venv/python'}
    env = local.test_environment(context)
    assert env['DATABASE_URL'] == env['TEST_DATABASE_URL'] == context['test_url']
    assert not {'LLM_API_KEY', 'ORACLE_SSH_KEY', 'GITHUB_RUN_ID', 'PGSERVICE'} & env.keys()


@pytest.mark.parametrize('role,command', [('preview', f'production credentials {SHA} '+ 'b'*64 +' '+ 'c'*64), ('production', 'preview cleanup 17'), ('production', f'preview lock 17 {SHA} '+ 'b'*64 +' '+ 'c'*64)])
def test_forced_receiver_role_cannot_cross_environments(role, command):
    result = subprocess.run([sys.executable, str(ROOT / 'scripts/oracle-deploy-receiver.py'), role, command], capture_output=True, text=True)
    assert result.returncode == 1
    assert result.stderr.strip() == 'production deployment rejected'


def test_check_phase_attests_unprivileged_ci_without_running_candidate_code(monkeypatch):
    local = module('deploy-oracle-release')
    calls = []
    monkeypatch.setattr(local, 'revalidate', lambda context: calls.append('exact CI receipt'))
    monkeypatch.setattr(local, 'tracked_unchanged', lambda context: calls.append('immutable source'))
    monkeypatch.setattr(local, 'run', lambda *args, **kwargs: pytest.fail('candidate executable on credentialed runner'))
    local.phase({}, 'check')
    assert calls == ['exact CI receipt', 'immutable source']


def test_migration_and_preflight_only_dispatch_bounded_target_operations(monkeypatch):
    import types
    local = module('deploy-oracle-release')
    identity = object()
    fake = types.ModuleType('database_identity')
    fake.DatabaseIdentity = types.SimpleNamespace(from_json=lambda payload: identity)
    fake.resolve_live_identity = lambda dsn: identity
    monkeypatch.setitem(sys.modules, 'database_identity', fake)
    calls = []
    monkeypatch.setattr(local, 'remote', lambda context, action: calls.append(action) or b'{}')
    monkeypatch.setattr(local, 'run', lambda *args, **kwargs: pytest.fail('candidate executable on credentialed runner'))
    local.phase({'target_url': 'not-a-real-connection'}, 'migrate')
    local.phase({'target_url': 'not-a-real-connection'}, 'preflight')
    assert calls == ['verify', 'identity', 'migrate', 'verify', 'identity', 'preflight']


def test_production_migration_and_preflight_only_run_in_bounded_own_env_container(host):
    _, release, source, control, log, state = host
    release.migrate(NEW)
    release.preflight(NEW)
    commands = [json.loads(line)['args'] for line in log.read_text().splitlines()]
    operations = [args for args in commands if args[0] == 'run']
    assert len(operations) == 2
    for args in operations:
        assert args[args.index('--cpus') + 1] == '2'
        assert args[args.index('--memory') + 1] == '2g'
        assert args[args.index('--pids-limit') + 1] == '256'
        assert args[args.index('--env-file') + 1] == str(release.root.parents[1] / '.env.production')
        assert args[args.index('--network') + 1] == 'openqms_openqms_internal'
        assert NEW['backend'] in args
        assert not {'-v', '--volume', '--mount', '--privileged', '--network=host'} & set(args)
    assert operations[0][-5:] == ['python', '-m', 'alembic', 'upgrade', 'head']
    assert operations[1][-3:] == ['python', '-m', 'app.services.capa_doc_gate_preflight']


def test_cleanup_waits_for_orphaned_inflight_operation_before_ready_or_deleting(tmp_path):
    import fcntl
    import select
    operation = tmp_path / 'operation'
    deleted = tmp_path / 'deleted'
    script = tmp_path / 'cleanup.py'
    script.write_text(f'''import importlib.util,sys,types
from pathlib import Path
spec=importlib.util.spec_from_file_location('receiver',{str(ROOT / 'scripts/oracle-deploy-receiver.py')!r})
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
m.LOCK=Path({str(tmp_path / 'global')!r});m.OPERATION=Path({str(operation)!r})
m.installed=lambda kind:types.SimpleNamespace(helper=types.SimpleNamespace(cleanup=lambda pr:Path({str(deleted)!r}).write_text(pr)))
sys.argv=['receiver','preview','preview cleanup 17']
m.main()
''')
    with operation.open('a') as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        process = subprocess.Popen([sys.executable, str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            # Global lease is absent, but an earlier in-flight operation still owns
            # the secondary lock. Cleanup cannot even announce READY yet.
            assert not select.select([process.stdout], [], [], 0.3)[0]
            assert not deleted.exists()
            fcntl.flock(held, fcntl.LOCK_UN)
            assert select.select([process.stdout], [], [], 5)[0]
            assert process.stdout.readline() == b'READY\n'
            assert not deleted.exists()
            process.stdin.write(b'CLEANUP\n')
            process.stdin.flush()
            process.stdin.close()
            assert process.wait(timeout=5) == 0
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
    assert deleted.read_text() == '17'


@pytest.mark.parametrize('configured', [None, '', '{"https://erp.factory.example":["10.20.30.15/32"]}'])
def test_production_controller_propagates_only_file_erp_policy_with_safe_legacy_default(host, monkeypatch, configured):
    helper, release, *_ = host
    envfile = helper.APP / '.env.production'
    if configured is not None:
        envfile.write_text(envfile.read_text() + f'ERP_ALLOWED_ORIGINS={configured}\n')
    monkeypatch.setenv('ERP_ALLOWED_ORIGINS', '{"https://ambient.invalid":["0.0.0.0/0"]}')
    expected = configured or '{}'
    assert helper.settings()['ERP_ALLOWED_ORIGINS'] == expected
    calls = []
    def record(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, b'', b'')
    monkeypatch.setattr(helper, 'run', record)
    release.compose('config')
    compose = next(options for argv,options in calls if argv[:2] == ['docker','compose'])
    assert compose['env']['ERP_ALLOWED_ORIGINS'] == expected
    assert 'DATABASE_URL' not in compose['env']


def test_shared_runner_umask_preserves_release_metadata_archive_contract(tmp_path):
    import os
    import tarfile

    local = module('deploy-oracle-release')
    source = tmp_path / 'source'
    source.mkdir(mode=0o700)
    bundle = tmp_path / 'release.tar'
    expected = {'.release-manifest': b'fixture-manifest\n', '.release-sha': b'a' * 40 + b'\n'}
    previous = os.umask(0o077)
    try:
        local.write_release_metadata(source, expected['.release-manifest'], 'a' * 40)
        with tarfile.open(bundle, 'w') as archive:
            for name in expected:
                archive.add(source / name, arcname=name)
    finally:
        os.umask(previous)
    assert source.stat().st_mode & 0o777 == 0o700
    with tarfile.open(bundle) as archive:
        assert {entry.name: entry.mode for entry in archive} == dict.fromkeys(expected, 0o644)
        assert {name: archive.extractfile(name).read() for name in expected} == expected


@pytest.mark.parametrize('fail', [False, True])
def test_postgres_rollout_uses_trusted_overlay_and_only_active_services(host, fail):
    helper, release, _, control, log, state = host
    path = helper.APP / '.env.production'
    lines = [line for line in path.read_text().splitlines() if not line.startswith('NEO4J_')]
    path.write_text(('\n'.join(lines) + '\n').replace('GRAPH_REPOSITORY=neo4j', 'GRAPH_REPOSITORY=postgres'))
    old = {key: value for key, value in OLD.items() if key != 'graph-worker'}
    state.write_text(json.dumps({'runtime': old, 'fail_up': fail}))
    (release.root / 'previous-runtime.json').write_text(json.dumps({'previous_images': old}))
    if fail:
        with pytest.raises(RuntimeError, match='prior application images restored'):
            release.rollout(NEW)
        rollback = json.loads((release.root / 'rollback-images.json').read_text())
        assert set(rollback['services']) == {'backend', 'web'}
        assert release.runtime() == old
    else:
        release.rollout(NEW)
        assert release.runtime() == {**old, **NEW}
    calls = [json.loads(line)['args'] for line in log.read_text().splitlines()]
    assert 'graph-worker' not in str(calls)
    compose = [args for args in calls if args[0] == 'compose']
    assert len(compose) == (2 if fail else 1)
    assert all(str(control / 'docker-compose.postgres.yml') in args for args in compose)


def test_dependency_build_failure_stops_before_database_or_ssh(local_config, monkeypatch):
    local = module('deploy-oracle-release')
    local_config['RELEASE_SHA'] = subprocess.check_output(
        ['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    monkeypatch.setattr(local, 'validate', lambda _: local_config.copy())
    monkeypatch.setattr(local, 'revalidate', lambda _: None)
    original_run = local.run
    attempted = []

    def run(argv, **kwargs):
        if argv[0] == 'python3.11':
            return b''
        if argv[:3] == ['docker', 'buildx', 'build']:
            attempted.append(argv)
            raise RuntimeError('untrusted output')
        assert argv[0] not in ('docker', 'ssh') and 'pip' not in argv
        return original_run(argv, **kwargs)

    monkeypatch.setattr(local, 'run', run)
    monkeypatch.setattr(local, 'create_test_database', lambda *_: pytest.fail('database reached'))
    with pytest.raises(local.RunnerStepError) as err:
        local.deploy()
    assert len(attempted) == 1
    assert str(err.value) == 'Oracle release stopped at runner trusted Python setup'


BUILD_INPUTS = ('backend/Dockerfile', 'backend/requirements.lock', 'frontend/Dockerfile.prod',
                'frontend/Dockerfile.prod.dockerignore', 'frontend/package.json', 'frontend/package-lock.json')


@pytest.mark.parametrize('changed', BUILD_INPUTS)
def test_unreviewed_production_build_inputs_fail_before_docker(tmp_path, monkeypatch, changed):
    remote = module('oracle-production-remote')
    monkeypatch.setattr(remote, 'BASE', tmp_path)
    release = remote.Release(SHA, 'b' * 64, 'c' * 64)
    monkeypatch.setattr(release, 'verify', lambda: None)
    monkeypatch.setattr(remote, 'run', lambda *_: pytest.fail('must reject before Docker'))
    approved = (ROOT / 'scripts/oracle-controller-files.txt').read_text().splitlines()
    for filename in BUILD_INPUTS:
        assert filename in approved
        for directory in (release.source, release.control):
            path = directory / filename
            path.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(ROOT / filename, path)
    (release.source / changed).write_text('not approved')
    with pytest.raises(ValueError, match='differs from trusted controller'):
        release.build()


@pytest.mark.parametrize('fault', [None, 'demo-off', 'absent', 'foreign-network', 'unbounded', 'remote', 'policy-drift'])
def test_production_uses_only_verified_builder_for_each_image(tmp_path, monkeypatch, fault):
    remote = module('oracle-production-remote')
    release = remote.Release(SHA, 'b' * 64, 'c' * 64)
    monkeypatch.setattr(release, 'verify', lambda: None)
    monkeypatch.setattr(release, 'image_ids', lambda: NEW)
    monkeypatch.setattr(remote, 'digest', lambda _: 'trusted')
    release.control = ROOT
    monkeypatch.setattr(remote.Path, 'is_dir', lambda _: True)
    monkeypatch.setenv('SECRET_KEY', 'cannot-enter-build')
    monkeypatch.setenv('BUILDX_BUILDER', 'ambient')
    public = dict(VITE_PUBLIC_DEMO_ENABLED='true', VITE_PUBLIC_DEMO_USERNAME='viewer',
                  VITE_PUBLIC_DEMO_PASSWORD='demo', VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS='[]',
                  VITE_A7S_ENABLED='true')
    if fault == 'demo-off':
        public['VITE_PUBLIC_DEMO_ENABLED'] = 'false'
    spec = dict(services=dict(web=dict(build=dict(args=dict(public, RELEASE_SHA=SHA)),
                                       environment=dict(SECRET_KEY='cannot-enter-build'))))
    def config(*args):
        assert args == ('config', '--format', 'json')
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(spec).encode())
    monkeypatch.setattr(release, 'compose', config)
    builds = []
    policies = []
    def policy():
        policies.append(True)
        if len(policies) == 2 and fault == 'policy-drift':
            raise ValueError('changed rules')
    monkeypatch.setattr(remote, 'require_routed_filter', policy, raising=False)
    network = 'openqms-preview-build'
    builder = 'openqms-preview-builder'
    def run(argv, *, env=None):
        def result(payload):
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps([payload]).encode())
        if argv[:3] == ['docker', 'context', 'inspect']:
            return result(dict(Name='default', Endpoints=dict(docker=dict(Host='unix:///var/run/docker.sock'))))
        if argv[:3] == ['docker', 'network', 'inspect']:
            edge = argv[3] == 'openqms-preview-edge'
            return result(dict(Name=argv[3], Id='d'*64, Driver='bridge', EnableIPv6=False, Internal=False,
                               Options={'com.docker.network.bridge.name': 'br-oq-edge' if edge else 'br-oq-build'},
                               Containers={'e'*64: {}}, IPAM=dict(Driver='default', Config=[remote.EDGE_IPAM])))
        if argv[:2] == ['docker', 'inspect']:
            if fault == 'absent':
                raise RuntimeError('builder missing')
            networks = {network: dict(NetworkID='d'*64)}
            if fault == 'foreign-network':
                networks['bridge'] = {}
            limits = dict(NetworkMode=network, CpuQuota=0, CpuPeriod=0, NanoCpus=2000000000,
                          PidsLimit=512, Memory=0 if fault == 'unbounded' else 2147483648)
            return result(dict(HostConfig=limits, NetworkSettings=dict(Networks=networks),
                               State=dict(Running=True), Id='e'*64, Name='/buildx_buildkit_'+builder+'0'))
        if argv == ['docker', 'buildx', 'inspect', builder]:
            endpoint = 'ssh://other' if fault == 'remote' else 'default'
            output = (f'Name: {builder}\nDriver: docker-container\nNodes:\nName: {builder}0\n'
                      f'Endpoint: {endpoint}\nStatus: running\nDriver Options: network="{network}"\n')
            return subprocess.CompletedProcess(argv, 0, stdout=output.encode())
        assert argv[:6] == ['docker', 'buildx', 'build', '--builder', builder, '--load']
        assert not {'--secret', '--ssh', '--allow', '--env-file', '--network'} & set(argv)
        assert 'cannot-enter-build' not in repr((argv, env)) and 'ambient' not in repr((argv, env))
        assert env is not None and set(env) <= {'PATH', 'HOME'}
        assert 'RELEASE_SHA='+SHA in argv
        builds.append(argv)
    monkeypatch.setattr(remote, 'run', run)
    if fault not in (None, 'demo-off'):
        with pytest.raises((ValueError, RuntimeError)):
            release.build()
        assert len(builds) == (1 if fault == 'policy-drift' else 0)
    else:
        assert release.build() == NEW
        assert len(policies) == 2
        backend, web = builds
        assert 'openqms-backend:prod' in backend and 'OPENQMS_BUILD_PROFILE=production' in backend
        assert 'PIP_INDEX_URL=https://pypi.org/simple' in backend
        assert 'openqms-web:prod' in web
        if fault == 'demo-off':
            assert not any(arg.startswith('VITE_') for arg in web)
        else:
            assert all(f'{key}={value}' in web for key, value in public.items())


@pytest.mark.parametrize('change', [
    {'resolved': 'https://example.org/library.tgz'}, {'link': True},
    {'integrity': ''}, {'integrity': 'sha512-short'}, {'version': '../different'},
])
def test_production_refuses_unverified_dependency_sources(change):
    remote = module('oracle-production-remote')
    lock = json.loads((ROOT / 'frontend/package-lock.json').read_text())
    lock['packages']['node_modules/axios'].update(change)
    with pytest.raises(ValueError, match='unapproved production web dependency'):
        remote.verify_web_lock(lock)
