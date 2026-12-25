"""The installed receiver must enforce its own budgets without trusting the sender."""
import importlib.util
import io
from pathlib import Path
import tarfile
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/oracle-deploy-receiver.py'
spec = importlib.util.spec_from_file_location('archive_receiver', SCRIPT)
receiver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(receiver)


def archive(*items):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode='w', format=tarfile.PAX_FORMAT) as out:
        for name, content in items:
            member = tarfile.TarInfo(name)
            if content is None:
                member.type = tarfile.DIRTYPE
                out.addfile(member)
            else:
                member.size = len(content)
                out.addfile(member, io.BytesIO(content))
    return data.getvalue()


@pytest.fixture
def stage(tmp_path, monkeypatch):
    base = tmp_path / 'preview'
    installed = tmp_path / 'installed'
    installed.mkdir()
    monkeypatch.setattr(receiver, 'INSTALLED', installed)
    monkeypatch.setattr(receiver, 'BASE', tmp_path / 'production')
    target = base / 'releases' / 'verified'

    def run(payload, *, valid=False):
        def factory(*args):
            assert valid, 'must reject before release verification'
            return SimpleNamespace(root=target, verify=lambda: None)

        monkeypatch.setattr(receiver, 'sys', SimpleNamespace(stdin=SimpleNamespace(buffer=io.BytesIO(payload))))
        try:
            receiver.stage(['stage', 'sha', 'manifest', 'controller'], factory, base)
        finally:
            assert not list((base / 'releases').glob('.stage-*'))
            if not valid:
                assert not target.exists()
        return target / 'source'
    return run


@pytest.mark.parametrize('limit,cap,items', [
    ('MAX_MEMBERS', 1, [('first/', None), ('first/n', b'')]),
    ('MAX_FILES', 1, [('first', b''), ('next', b'')]),
    ('MAX_DIRS', 1, [('a/', None), ('b/', None)]),
    ('MAX_DIRS', 1, [('a/b/item', b'')]),
    ('MAX_DEPTH', 2, [('a/b/item', b'')]),
    ('MAX_PATH_BYTES', 4, [('数据', b'')]),
    ('MAX_PATH_TOTAL', 5, [('abc', b''), ('def', b'')]),
    ('MAX_PATH_TOTAL', 5, [('ab/cd', b'')]),
    ('MAX_FILE_BYTES', 1, [('first', b'ab')]),
    ('MAX_CONTENT_BYTES', 3, [('first', b'ab'), ('next', b'cd')]),
    ('MAX_RAW_BYTES', 10239, [('first', b'')]),
])
def test_oversize_rejected_before_creating_offending_entry(stage, monkeypatch, limit, cap, items):
    monkeypatch.setattr(receiver, limit, cap)
    created = []
    original = Path.open

    def checked_open(path, mode='r', *args, **kwargs):
        if mode == 'xb':
            created.append(path.name)
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', checked_open)
    with pytest.raises(ValueError):
        stage(archive(*items))
    if limit != 'MAX_RAW_BYTES':
        assert Path(items[-1][0]).name not in created


def test_utf8_paths_explicit_and_implicit_directories_share_budget(stage, monkeypatch):
    name = 'a/' + '零件' * 20
    payload = archive(('a/', None), (name, b'ok'), ('a/empty', b''))
    monkeypatch.setattr(receiver, 'MAX_DIRS', 1)
    monkeypatch.setattr(receiver, 'MAX_FILES', 2)
    monkeypatch.setattr(receiver, 'MAX_RAW_BYTES', len(payload))
    source = stage(payload, valid=True)
    assert (source / name).read_bytes() == b'ok'
    assert (source / 'a/empty').read_bytes() == b''


def test_metadata_cannot_request_unbounded_read(stage):
    member = tarfile.TarInfo('metadata')
    member.type = tarfile.XHDTYPE
    member.size = 8193
    with pytest.raises(ValueError, match='metadata'):
        stage(member.tobuf())


@pytest.mark.parametrize('case', ['sparse', 'pax-size', 'pax-mtime', 'link', 'bad-mode', 'duplicate', 'escape', 'truncated', 'extra'])
def test_untrusted_metadata_and_paths(stage, case):
    member = tarfile.TarInfo('item')
    data = archive(('item', b''))
    if case == 'sparse':
        member.pax_headers = {'GNU.sparse.map': '0,1'}
        data = member.tobuf() + bytes(1024)
    elif case == 'pax-size':
        member.pax_headers = {'size': '100'}
        data = member.tobuf() + bytes(1024)
    elif case == 'pax-mtime':
        member.pax_headers = {'mtime': 'invalid'}
        data = member.tobuf() + bytes(1024)
    elif case == 'link':
        member.type = tarfile.SYMTYPE
        data = member.tobuf() + bytes(1024)
    elif case == 'bad-mode':
        member.mode = 0o777
        data = member.tobuf() + bytes(1024)
    elif case == 'duplicate':
        data = archive(('same', b''), ('same', b''))
    elif case == 'escape':
        data = archive(('../outside', b''))
    elif case == 'truncated':
        data = archive(('item', b'ok'))[:513]
    else:
        data += b'junk'
    with pytest.raises(ValueError):
        stage(data)


@pytest.mark.parametrize('blocks,inodes', [(1, 1000000), (1000000, 1)])
def test_preview_preserves_host_reserve(stage, monkeypatch, blocks, inodes):
    monkeypatch.setattr(receiver.os, 'statvfs', lambda path: SimpleNamespace(
        f_bavail=blocks, f_frsize=4096, f_favail=inodes,
    ))
    with pytest.raises(ValueError, match='reserve'):
        stage(archive(('item', b'ok')))
