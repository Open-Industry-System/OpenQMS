"""Probe the deployed employee path once, without starting or advancing an 8D task."""
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
import urllib.request
from uuid import NAMESPACE_URL, UUID, uuid5

ORIGINS = {'https://test-openqms.smartindustry.world', 'https://test.preview.openqms.smartindustry.world'}
PROFILES = {'model_d4_candidate_v1': 'r6-d4-acceptance', 'model_d5_proposal_r6_v1': 'r6-d5-acceptance'}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(opener, origin, slot, path, *, body=None, token=None):
    headers = {'User-Agent': 'OpenQMS-Preview-Health/1.0',
               'Accept': 'application/json', 'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    url = origin + '/api/' + path
    req = urllib.request.Request(url, headers=headers, data=None if body is None else json.dumps(body).encode())
    with opener.open(req, timeout=50) as response:
        if (response.url != url or response.headers.get('X-OpenQMS-Test-PR') != str(slot['pr'])
                or response.headers.get('X-OpenQMS-Test-Version') != slot['merge']
                or response.headers.get('X-OpenQMS-R6-Lease') != slot['lease']):
            raise ValueError('R6 preview identity changed')
        if path == 'auth/logout' and response.status == 204:
            return
        if response.status != 200 or response.headers.get_content_type() != 'application/json':
            raise ValueError('R6 preview API unavailable')
        raw = response.read(262145)
        if len(raw) > 262144:
            raise ValueError('Unexpected R6 response length')
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError('Invalid R6 response')
        return data


def check(origin, slot, report_id, installations_sha256):
    """Use only the public demo identity. Do not log tokens, report data or provider text."""
    if (origin not in ORIGINS or not re.fullmatch('[a-f0-9]{32}', slot['lease'])
            or report_id != str(uuid5(NAMESPACE_URL, f"openqms.test/r6/r6-{slot['lease']}/8d"))):
        raise ValueError('Invalid R6 probe target')
    initializer = runpy.run_path(str(Path(__file__).with_name('oracle-preview-initialize.py')))
    employee, = [item for item in initializer['public_demo_accounts']() if item['username'] == 'demo-engineer']
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    stage = 'login'

    def call(path, **kwargs):
        return request(opener, origin, slot, path, **kwargs)

    try:
        session = call('auth/login', body=employee)
        token = session['access_token']
        refresh = session['refresh_token']
        if not isinstance(token, str) or not re.fullmatch('[A-Za-z0-9_.-]{1,8192}', token):
            raise ValueError
        try:
            stage = 'employee'
            actor = session['user']
            if (actor['username'] != employee['username'] or actor['role_key'] != 'field_qe'
                    or actor['is_active'] is not True or actor['agent_task_runtime_enabled'] is not True
                    or call('agent/tasks/availability', token=token)['enabled'] is not True):
                raise ValueError
            stage = 'report'
            report = call('capa/' + report_id, token=token)
            if report['report_id'] != report_id or report['document_no'] != '8D-R6-ACCEPTANCE':
                raise ValueError
            stage = 'deployments'
            models = call('agent/models', token=token)['items']
            ids = {}
            for profile, version in PROFILES.items():
                model, = [item for item in models if item['profile'] == profile]
                if model['version'] != version or model['kind'] != 'cloud':
                    raise ValueError
                ids[version] = str(UUID(model['installation_id']))
            if (len(set(ids.values())) != 2
                    or sha256(json.dumps(ids, sort_keys=True).encode()).hexdigest() != installations_sha256):
                raise ValueError
            # A blank D4 has no proof for D5. Only check the currently eligible
            # installation here. The trusted host verifies both grant sets.
            if report['status'] == 'D4_ROOT_CAUSE' and not report.get('d4_root_cause'):
                plugins = call('agent/tasks/installations?report_id=' + report_id, token=token)['items']
                if not any(p['plugin_key'] == 'openqms.controlled-d5-model'
                           and p['installation_id'] == ids['r6-d4-acceptance'] for p in plugins):
                    raise ValueError
            stage = 'assistant'
            answer = call('agent/assistant', token=token, body={
                'report_id': report_id, 'question': '仅用一句话介绍 5Why 的用途。请直接回答，不要查询或操作报告。'})
            if (answer['llm_available'] is not True or not isinstance(answer['answer'], str)
                    or not answer['answer'].strip() or answer['actions'] != [] or answer['sources'] != []):
                raise ValueError
            stage = 'logout'
        finally:
            call('auth/logout', body={'refresh_token': refresh})
    except (KeyError, TypeError, ValueError, OSError, RecursionError):
        raise ValueError(f'R6 employee probe failed at {stage}') from None
