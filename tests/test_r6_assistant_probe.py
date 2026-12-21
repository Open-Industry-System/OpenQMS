"""Release check uses the employee interface and leaves the synthetic report untouched."""
from hashlib import sha256
import json
from email.message import Message
from io import BytesIO
from pathlib import Path
import runpy
from uuid import NAMESPACE_URL, uuid5

import pytest

PROBE = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/check-r6-assistant.py'))
SLOT = {'pr': 46, 'merge': 'b'*40, 'lease': 'c'*32}
ORIGIN = 'https://test-openqms.smartindustry.world'
IDS = {version: str(uuid5(NAMESPACE_URL, profile)) for profile, version in PROBE['PROFILES'].items()}
DIGEST = sha256(json.dumps(IDS, sort_keys=True).encode()).hexdigest()
REPORT = str(uuid5(NAMESPACE_URL, f"openqms.test/r6/r6-{SLOT['lease']}/8d"))


@pytest.fixture
def site(monkeypatch):
    deployments = [dict(profile=profile, version=version, kind='cloud',
                        installation_id=str(uuid5(NAMESPACE_URL, profile)))
                   for profile, version in PROBE['PROFILES'].items()]
    urls = {
        'auth/login': dict(user=dict(username='demo-engineer', role_key='field_qe',
                                     agent_task_runtime_enabled=True, is_active=True),
                           access_token='probe-only', refresh_token='synthetic-refresh'),
        'agent/tasks/availability': {'enabled': True},
        'capa/'+REPORT: dict(document_no='8D-R6-ACCEPTANCE', report_id=REPORT, status='D4_ROOT_CAUSE'),
        'agent/models': {'items': deployments},
        'agent/tasks/installations?report_id='+REPORT: {'items': [
            dict(plugin_key='openqms.controlled-d5-model', installation_id=deployments[0]['installation_id'])]},
        'agent/assistant': dict(answer='分析根本原因', llm_available=True, sources=[], actions=[]),
        'auth/logout': None,
    }
    called = []
    headers = {'X-OpenQMS-Test-PR': '46', 'X-OpenQMS-Test-Version': SLOT['merge'],
               'X-OpenQMS-R6-Lease': SLOT['lease'], 'Content-Type': 'application/json'}

    class Site:
        def open(self, request, timeout):
            path = request.full_url.removeprefix(ORIGIN+'/api/')
            called.append(path)
            if path.startswith('auth/'):
                assert request.get_header('Authorization') is None
            else:
                assert request.get_header('Authorization') == 'Bearer probe-only'
            if path == 'agent/assistant':
                assert json.loads(request.data)['report_id'] == REPORT
            elif not path.startswith('auth/'):
                assert request.get_method() == 'GET'
            response = BytesIO(json.dumps(urls[path]).encode())
            response.headers = Message()
            for key, value in headers.items():
                response.headers[key] = value
            response.status = 204 if path == 'auth/logout' else 200
            response.url = request.full_url
            return response

    monkeypatch.setattr(PROBE['urllib'].request, 'build_opener', lambda *_: Site())
    return urls, headers, called


def test_no_report_task_or_formal_write(site):
    urls, _, called = site
    PROBE['check'](ORIGIN, SLOT, REPORT, DIGEST)
    assert called == list(urls)


@pytest.mark.parametrize('header', ['X-OpenQMS-Test-PR', 'X-OpenQMS-Test-Version', 'X-OpenQMS-R6-Lease'])
def test_every_response_must_be_current(site, header):
    _, headers, called = site
    headers[header] = 'stale'
    with pytest.raises(ValueError, match='login'):
        PROBE['check'](ORIGIN, SLOT, REPORT, DIGEST)
    assert called == ['auth/login']


@pytest.mark.parametrize('field,bad', [
    ('role_key', 'manager'), ('agent_task_runtime_enabled', False), ('deployments', []),
    ('installation', []), ('answer', ' '), ('actions', ['draft']), ('llm_available', False),
])
def test_incomplete_or_misconfigured_previews_cannot_pass(site, field, bad):
    urls, _, called = site
    if field == 'deployments':
        urls['agent/models']['items'].pop()
    elif field == 'installation':
        urls['agent/tasks/installations?report_id='+REPORT]['items'] = bad
    elif field in urls['auth/login']['user']:
        urls['auth/login']['user'][field] = bad
    else:
        urls['agent/assistant'][field] = bad
    with pytest.raises(ValueError, match='R6 employee probe failed') as error:
        PROBE['check'](ORIGIN, SLOT, REPORT, DIGEST)
    assert called[-1] == 'auth/logout'
    assert 'probe-only' not in str(error.value)


def test_foreign_report_and_origin_blocked_before_login(site):
    for origin, report in [('https://other.example', REPORT), (ORIGIN, 'other')]:
        with pytest.raises(ValueError, match='target'):
            PROBE['check'](origin, SLOT, report, DIGEST)
    assert not site[2]


@pytest.mark.parametrize('index', [0, 1])
def test_public_model_must_use_the_host_approved_installation(site, index):
    urls, _, called = site
    urls['agent/models']['items'][index]['installation_id'] = str(uuid5(NAMESPACE_URL, 'stale'))
    with pytest.raises(ValueError, match='deployments'):
        PROBE['check'](ORIGIN, SLOT, REPORT, DIGEST)
    assert 'agent/assistant' not in called
    assert called[-1] == 'auth/logout'
