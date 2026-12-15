import io
from pathlib import Path
import runpy
from types import SimpleNamespace

import pytest


GATE = runpy.run_path(str(Path(__file__).parents[1] / 'scripts/check-shared-preview-models.py'))
CHECK = GATE['check']
CONTEXT = CHECK.__globals__
HEAD = 'a' * 40
MERGE = 'b' * 40


@pytest.mark.parametrize('pr, version', [('45', MERGE), ('46', 'c' * 40), ('46', None)])
def test_healthy_public_route_with_wrong_identity_blocks_model_probe(monkeypatch, pr, version):
    class Response(io.BytesIO):
        url = GATE['ORIGIN'] + '/api/health'
        status = 200
        headers = {'X-OpenQMS-Test-PR': pr, 'X-OpenQMS-Test-Version': version}

    monkeypatch.setitem(CONTEXT, 'github_target', lambda _: (HEAD, MERGE))
    monkeypatch.setitem(CONTEXT, 'urlopen', lambda *args, **kw: Response(b'{"status":"ok"}'))

    def no_model_calls(*args):
        pytest.fail('a stale or unrelated route must not trigger model calls')

    monkeypatch.setitem(CONTEXT, 'check_host_models', no_model_calls)
    with pytest.raises(ValueError, match='latest GitHub merge'):
        CHECK(46, Path('ssh.config'))


def test_healthy_latest_preview_with_unavailable_models_cannot_pass(monkeypatch):
    monkeypatch.setitem(CONTEXT, 'github_target', lambda _: (HEAD, MERGE))
    monkeypatch.setitem(CONTEXT, 'check_public_version', lambda *_: None)
    monkeypatch.setattr(CONTEXT['subprocess'], 'run', lambda *args, **kw: SimpleNamespace(returncode=1))
    with pytest.raises(ValueError, match='failed the model readiness probe'):
        CHECK(46, Path('ssh.config'))


def test_release_change_during_probes_invalidates_gate(monkeypatch):
    targets = iter([(HEAD, MERGE), (HEAD, 'c' * 40)])
    monkeypatch.setitem(CONTEXT, 'github_target', lambda _: next(targets))
    monkeypatch.setitem(CONTEXT, 'check_public_version', lambda *_: None)
    monkeypatch.setitem(CONTEXT, 'check_host_models', lambda *_: None)
    with pytest.raises(ValueError, match='changed during model verification'):
        CHECK(46, Path('ssh.config'))


def test_release_and_public_headers_are_rechecked_after_model_probes(monkeypatch):
    events = []
    monkeypatch.setitem(CONTEXT, 'github_target', lambda pr: events.append(('git', pr)) or (HEAD, MERGE))
    monkeypatch.setitem(CONTEXT, 'check_public_version', lambda pr, merge: events.append(('public', pr, merge)))
    monkeypatch.setitem(CONTEXT, 'check_host_models', lambda pr, merge, _: events.append(('models', pr, merge)))
    assert CHECK(46, Path('ssh.config')) == MERGE
    assert events == [('git', 46), ('public', 46, MERGE), ('models', 46, MERGE),
                      ('git', 46), ('public', 46, MERGE)]
