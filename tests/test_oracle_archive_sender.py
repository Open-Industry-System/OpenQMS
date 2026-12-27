"""Exercise release budgets with tiny local repositories and no deployment."""
from io import BytesIO
from pathlib import Path
import runpy
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
SENDER = runpy.run_path(str(ROOT / 'scripts/deploy-oracle-release.py'))
RECEIVER = runpy.run_path(str(ROOT / 'scripts/oracle-deploy-receiver.py'))
OID = 'a' * 40


@pytest.mark.parametrize(('bound', 'value'), [
    ('MAX_MEMBERS', 3), ('MAX_FILES', 1), ('MAX_DIRS', 1), ('MAX_DEPTH', 2),
    ('MAX_PATH', 5), ('MAX_PATH_BYTES', 13), ('MAX_FILE_BYTES', 1), ('MAX_CONTENT', 2),
])
def test_limits_include_parents_and_empty_files(monkeypatch, bound, value):
    entries = [('a', '040000', OID, 0), ('a/b', '040000', OID, 0),
               ('a/b/一', '100644', OID, 2), ('a/b/x', '100755', OID, 1)]
    if bound in ('MAX_FILES', 'MAX_MEMBERS'):
        entries = [(name, mode, oid, 0) for name, mode, oid, _ in entries]
    check = SENDER['check_inventory']
    assert len(check(entries)) == 2
    monkeypatch.setitem(check.__globals__, bound, value)
    with pytest.raises(ValueError):
        check(entries)


@pytest.mark.parametrize('path', ['../file', '/file', 'a/../file', '.git/index', 'dir/file', 'a\nb'])
def test_reject_noncanonical_or_unlisted_parent(path):
    with pytest.raises(ValueError):
        SENDER['check_inventory']([(path, '100644', OID, 0)])


def test_listing_rejected_before_decoding_or_writing(monkeypatch):
    listing = SENDER['git_entries']
    monkeypatch.setitem(listing.__globals__, 'MAX_MEMBERS', 3)
    monkeypatch.setitem(listing.__globals__, 'MAX_PATH_BYTES', 16)
    huge = BytesIO(b'a' * 1024)
    with pytest.raises(ValueError, match='listing limit'):
        list(listing(huge))
    assert huge.tell() == 3 * 96 + 16 + 1
    with pytest.raises(ValueError, match='listing limit'):
        list(listing(BytesIO(b'one\0two\0')))  # plus both metadata files


@pytest.fixture
def commit(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(['git', *args], cwd=repo).decode().strip()

    git('init', '-q')
    (repo / '空').touch()
    (repo / 'src').mkdir()
    binary = repo / 'src' / ('b' * 110)
    binary.write_bytes(b'\x00\xfftest')
    binary.chmod(0o755)
    git('add', '--', 'src', '空')
    git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'fixture')
    monkeypatch.setitem(SENDER['materialize'].__globals__, 'TRUSTED', repo)
    return git('rev-parse', 'HEAD')


def test_preflight_includes_transport_metadata_before_materialization(tmp_path, commit, monkeypatch):
    source = tmp_path / 'source'
    source.mkdir()
    materialize = SENDER['materialize']
    monkeypatch.setitem(materialize.__globals__, 'MAX_FILES', 3)
    with pytest.raises(ValueError, match='inventory limit'):
        materialize(source, commit)
    assert not list(source.iterdir())


def test_pack_stream_and_independent_receiver(tmp_path, commit, monkeypatch):
    source = tmp_path / 'source'
    dest = tmp_path / 'dest'
    source.mkdir()
    dest.mkdir()
    files = SENDER['materialize'](source, commit)
    paths = b''.join(n.encode() + b'\0' for n in files if n not in SENDER['METADATA'])
    manifest = SENDER['run'](['python3', str(ROOT / 'scripts/check-release-tree.py'),
                              'create', '--root', str(source)], data=paths)
    SENDER['write_release_metadata'](source, manifest, commit)
    pack = SENDER['pack_release']
    archive = tmp_path / 'release.tar'
    pack(source, files, archive)
    with archive.open('rb') as stream:
        RECEIVER['receive_source'](stream, dest)
    for name, (mode, _, _) in files.items():
        assert (dest / name).read_bytes() == (source / name).read_bytes()
        assert (dest / name).stat().st_mode & 0o777 == int(mode, 8) & 0o777
    monkeypatch.setitem(pack.__globals__, 'MAX_TAR', archive.stat().st_size - 1)
    with pytest.raises(ValueError, match='TAR limit'):
        pack(source, files, tmp_path / 'limited.tar')
    (source / '空').write_bytes(b'changed')
    with pytest.raises(ValueError, match='changed'):
        pack(source, files, tmp_path / 'changed.tar')
