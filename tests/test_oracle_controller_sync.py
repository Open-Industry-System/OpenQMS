"""Test the root receiver with an isolated Git origin and no network or host writes."""
import hashlib
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIST = 'scripts/oracle-controller-files.txt'
ORIGIN = 'https://github.com/Open-Industry-System/OpenQMS.git'


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def digest(data):
    return hashlib.sha256(data).hexdigest()


PREVIOUS = (digest(b'previous') + '  previous.py\n').encode()


@pytest.fixture
def host(tmp_path, monkeypatch):
    receiver = load('oracle-deploy-receiver')
    root = tmp_path / 'controller'
    root.mkdir()
    (root / 'controller.sha256').write_bytes(PREVIOUS)
    (root / 'previous.py').write_bytes(b'previous')
    monkeypatch.setattr(receiver, 'INSTALLED', root)
    monkeypatch.setattr(receiver, 'OPERATION', tmp_path / 'operation')
    monkeypatch.setattr(receiver, 'SHARED_MODE', tmp_path / 'mode')
    monkeypatch.setattr(receiver, 'require_lease', Mock())
    # CI runners do not own root files. Keep all other checks and imports real.
    monkeypatch.setattr(receiver, 'check_ownership', lambda path: None)
    return receiver


@pytest.fixture
def origin(host, tmp_path, monkeypatch):
    repo = tmp_path / 'origin'
    repo.mkdir()
    subprocess.run(['git', 'init', '-q', '-b', 'main', repo], check=True)
    runner = load('deploy-oracle-release')
    assert runner.CONTROLLER_FILES == sorted(set(runner.CONTROLLER_FILES))
    for name in [LIST, *runner.CONTROLLER_FILES]:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, repo / name)
    real = subprocess.check_output

    def git(argv, **kwargs):
        assert argv[:3] == ['/usr/bin/git', '-c', 'http.followRedirects=false']
        assert 'GH_TOKEN' not in kwargs['env'] and kwargs['env']['GIT_CONFIG_NOSYSTEM'] == '1'
        if argv[3] == 'fetch':
            assert argv[-2:] == [ORIGIN, 'refs/heads/main']
            argv = [*argv[:-2], repo.as_uri(), argv[-1]]
        return real(argv, **kwargs)

    monkeypatch.setattr(host.subprocess, 'check_output', git)
    return repo


def commit(repo):
    subprocess.run(['git', 'add', '.'], cwd=repo, check=True)
    subprocess.run(['git', '-c', 'user.name=test', '-c', 'user.email=test@example.org',
                    'commit', '-qm', 'trusted controller'], cwd=repo, check=True)


def stage(host, monkeypatch, expected, kind='preview'):
    pr = ' 46' if kind == 'preview' else ''
    cmd = f'{kind} stage{pr} {"a"*40} {"b"*64} {expected}'
    monkeypatch.setattr(host.sys, 'argv', ['receiver', kind, cmd])
    dispatch = Mock()
    monkeypatch.setattr(host, 'dispatch', dispatch)
    host.main()
    dispatch.assert_called_once()


@pytest.mark.parametrize('kind', ['preview', 'production'])
def test_matching_controller_needs_no_network(host, monkeypatch, kind):
    monkeypatch.setattr(host, 'fetch_controller', lambda *_: pytest.fail('unexpected fetch'))
    stage(host, monkeypatch, digest(PREVIOUS), kind)


def test_tampered_installed_file_is_rejected_before_import(host, monkeypatch):
    (host.INSTALLED / 'previous.py').write_text('altered')
    with pytest.raises(ValueError, match='integrity check failed'):
        stage(host, monkeypatch, digest(PREVIOUS))
    host.dispatch.assert_not_called()


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux deployment host atomic directory exchange')
def test_stage_exchanges_verified_main_and_retains_old_tree(host, origin, monkeypatch):
    commit(origin)
    runner = load('deploy-oracle-release')
    manifest = ''.join(f'{runner.sha256(ROOT / name)}  {name}\n' for name in runner.CONTROLLER_FILES)
    stage(host, monkeypatch, digest(manifest.encode()))
    assert host.require_lease.call_count == 3
    assert (host.INSTALLED / 'controller.sha256').read_text() == manifest
    assert (host.INSTALLED / 'compose.preview.yml').read_bytes() == (ROOT / 'compose.preview.yml').read_bytes()
    old, = host.INSTALLED.parent.glob('oracle-production.previous.*')
    assert (old / 'controller.sha256').read_bytes() == PREVIOUS


@pytest.mark.parametrize('bad', ['wrong-hash', 'symlink', 'traversal', 'duplicate', 'missing', 'lease', 'import'])
def test_failed_sync_never_replaces_installed_controller(host, origin, monkeypatch, bad):
    names = origin / LIST
    if bad == 'symlink':
        (origin / 'compose.preview.yml').unlink()
        (origin / 'compose.preview.yml').symlink_to('docker-compose.prod.yml')
    if bad in ('traversal', 'duplicate', 'missing'):
        names.write_text({'traversal': '../outside\n', 'duplicate': 'a\na\n', 'missing': 'missing\n'}[bad])
    if bad == 'import':
        (origin / 'scripts/oracle-production-remote.py').write_text('syntax error')
    expected = '0' * 64
    if bad in ('lease', 'import'):
        manifest = ''.join(f'{digest((origin / n).read_bytes())}  {n}\n' for n in names.read_text().splitlines())
        expected = digest(manifest.encode())
    if bad == 'lease':
        host.require_lease.side_effect = [None, None, ValueError('lease expired')]
    commit(origin)
    with pytest.raises((ValueError, KeyError, SyntaxError)):
        stage(host, monkeypatch, expected)
    host.dispatch.assert_not_called()
    assert (host.INSTALLED / 'controller.sha256').read_bytes() == PREVIOUS
    assert not list(host.INSTALLED.parent.glob('oracle-production.previous.*'))


def test_sync_error_message_is_static(monkeypatch):
    runner = load('deploy-oracle-release')
    monkeypatch.setattr(runner, 'ssh_args', lambda _: ['ssh'])
    monkeypatch.setattr(runner, 'remote_command', lambda *_: ['preview', 'stage'])
    response = subprocess.CompletedProcess([], 1, b'private output', b'trusted controller sync failed\nprivate error')
    monkeypatch.setattr(runner.subprocess, 'run', lambda *_args, **_kwargs: response)
    with pytest.raises(runner.RemoteStepError, match='^Oracle release stopped at trusted controller sync$'):
        runner.remote({'ORACLE_SSH_TARGET': 'test'}, 'stage')
