from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from app.config import settings
from app.core.tenant_context import TenantContextMiddleware

PATHS = ['/api/agent/tasks', '/api/admin/agent-plugins', '/api/agent/runtime/capa/context']


class NoTenantLookup(TenantContextMiddleware):
    async def _resolve_by_slug(self, slug):
        raise AssertionError('peer gate must precede tenant database lookup')


@pytest.mark.asyncio
@pytest.mark.parametrize('peer,headers', [
    ('203.0.113.1', {}), ('127.0.0.2', {}), ('localhost', {}),
    ('127.0.0.1', {'Forwarded': 'for=127.0.0.1'}),
    ('127.0.0.1', {'X-Forwarded-For': '127.0.0.1'}),
    ('::1', {'X-Forwarded-Proto': 'https'}),
    ('127.0.0.1', {'X-Forwarded-Unrecognized': 'anything'}),
])
async def test_nonliteral_peer_or_any_forwarded_header_denied_before_database(monkeypatch, peer, headers):
    monkeypatch.setattr(settings, 'TENANT_MODE', 'dev')
    monkeypatch.setattr(settings, 'AGENT_TASK_RUNTIME_ENABLED', True)
    monkeypatch.setattr(settings, 'AGENT_LOCAL_TRIAL_MODE', 'local_metadata')
    app = FastAPI()
    app.add_middleware(NoTenantLookup)
    async with AsyncClient(transport=ASGITransport(app=app, client=(peer, 1234)), base_url='http://127.0.0.1') as client:
        for path in PATHS:
            response = await client.post(path, content='invalid JSON', headers={'X-Tenant-ID': 'never-resolved', **headers})
            assert response.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize('peer', ['127.0.0.1', '::1'])
async def test_literal_loopback_can_enter_without_affecting_legacy_paths(monkeypatch, peer):
    monkeypatch.setattr(settings, 'TENANT_MODE', 'single')
    monkeypatch.setattr(settings, 'AGENT_TASK_RUNTIME_ENABLED', True)
    monkeypatch.setattr(settings, 'AGENT_LOCAL_TRIAL_MODE', 'local_metadata')
    app = FastAPI()
    app.add_middleware(TenantContextMiddleware)
    @app.get('/api/agent/tasks')
    async def entered(): return {'entered': True}
    @app.get('/api/agent/sessions')
    async def legacy(): return {'legacy': True}
    async with AsyncClient(transport=ASGITransport(app=app, client=(peer, 1234)), base_url='http://127.0.0.1') as client:
        assert (await client.get('/api/agent/tasks')).status_code == 200
    async with AsyncClient(transport=ASGITransport(app=app, client=('203.0.113.1', 1234)), base_url='http://127.0.0.1') as client:
        assert (await client.get('/api/agent/sessions')).status_code == 200


@pytest.mark.asyncio
async def test_global_off_wins_before_peer_headers_body_and_tenant(monkeypatch):
    monkeypatch.setattr(settings, 'TENANT_MODE', 'dev')
    monkeypatch.setattr(settings, 'AGENT_TASK_RUNTIME_ENABLED', False)
    monkeypatch.setattr(settings, 'AGENT_LOCAL_TRIAL_MODE', 'local_metadata')
    app = FastAPI()
    app.add_middleware(NoTenantLookup)
    async with AsyncClient(transport=ASGITransport(app=app, client=('203.0.113.1', 1234)), base_url='http://127.0.0.1') as client:
        for path in PATHS:
            response = await client.post(path, content='invalid JSON', headers={'X-Tenant-ID': 'unresolved', 'Forwarded': 'for=127.0.0.1'})
            assert response.status_code == 404


EVIDENCE = '/api/agent/runtime/evidence/fmea.read_failure_chain'


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled,metadata,d4,status', [
    (True, 'local_metadata', False, 403),
    (True, 'disabled', True, 403),
    (False, 'local_metadata', True, 404),
])
async def test_every_runtime_route_is_gated_before_tenant_resolution(monkeypatch, enabled, metadata, d4, status):
    from app.api.agent_runtime import router

    monkeypatch.setattr(settings, 'TENANT_MODE', 'dev')
    monkeypatch.setattr(settings, 'AGENT_TASK_RUNTIME_ENABLED', enabled)
    monkeypatch.setattr(settings, 'AGENT_LOCAL_TRIAL_MODE', metadata)
    monkeypatch.setattr(settings, 'AGENT_D4_TEXT_LOCAL_TRIAL_ENABLED', d4)
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(NoTenantLookup)
    routes = {(method, route.path.replace('{capability}', 'fmea.read_failure_chain'))
              for route in router.routes for method in route.methods}
    assert {('GET', EVIDENCE), ('GET', EVIDENCE + '/sources'),
            ('POST', '/api/agent/runtime/capa/d5/checkpoints')} <= routes
    routes.update({('GET', EVIDENCE + '/'), ('GET', EVIDENCE + '/sources/')})
    async with AsyncClient(transport=ASGITransport(app=app, client=('203.0.113.1', 1234)),
                           base_url='http://127.0.0.1') as client:
        for method, path in sorted(routes):
            expected = 404 if path.endswith('/root-cause-text') and not d4 else status
            response = await client.request(method, path, headers={'X-Tenant-ID': 'never-resolved'})
            assert response.status_code == expected, path


@pytest.mark.asyncio
@pytest.mark.parametrize('peer,headers,mode,status', [
    (None, {}, 'local_metadata', 403),
    ('127.0.0.1', {'Forwarded': 'for=127.0.0.1'}, 'local_metadata', 403),
    ('::1', {'X-Forwarded-For': '127.0.0.1'}, 'local_metadata', 403),
    ('127.0.0.1', {}, 'local_metadata', 401),
    ('::1', {}, 'local_metadata', 401),
    ('203.0.113.1', {}, 'disabled', 401),
])
async def test_evidence_peer_gate_precedes_run_auth(monkeypatch, peer, headers, mode, status):
    from app.api.agent_runtime import router
    from app.database import get_db

    monkeypatch.setattr(settings, 'TENANT_MODE', 'single')
    monkeypatch.setattr(settings, 'AGENT_TASK_RUNTIME_ENABLED', True)
    monkeypatch.setattr(settings, 'AGENT_LOCAL_TRIAL_MODE', mode)
    monkeypatch.setattr(settings, 'AGENT_D4_TEXT_LOCAL_TRIAL_ENABLED', False)
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(TenantContextMiddleware)

    async def database():
        assert status == 401, 'database dependency must not run for a blocked peer'
        return None

    app.dependency_overrides[get_db] = database
    transport = ASGITransport(app=app, client=(peer, 1234) if peer else None)
    async with AsyncClient(transport=transport, base_url='http://127.0.0.1') as client:
        for path in (EVIDENCE, EVIDENCE + '/sources'):
            response = await client.get(path, headers=headers)
            assert response.status_code == status
            if status == 401:
                assert response.json()['detail'] == 'Invalid run credential'


@pytest.mark.asyncio
async def test_runtime_gate_follows_mounted_route_namespace(monkeypatch):
    monkeypatch.setattr(settings, 'TENANT_MODE', 'single')
    monkeypatch.setattr(settings, 'AGENT_TASK_RUNTIME_ENABLED', True)
    monkeypatch.setattr(settings, 'AGENT_LOCAL_TRIAL_MODE', 'local_metadata')
    app = FastAPI()
    app.add_middleware(TenantContextMiddleware)
    transport = ASGITransport(app=app, root_path='/qms', client=('203.0.113.1', 1234))
    async with AsyncClient(transport=transport, base_url='http://127.0.0.1/qms/') as client:
        for path in (EVIDENCE + '/', EVIDENCE + '/sources/', '/api/agent/runtime/new'):
            assert (await client.get(path)).status_code == 403
        assert (await client.get('/api/agent/runtime-other')).status_code == 404
