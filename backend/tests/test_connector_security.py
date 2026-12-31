"""Connector trust-boundary regressions; no provider/network/database access."""
import asyncio
import json
import socket
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from cryptography.fernet import Fernet

from app.config import settings
from app.schemas.erp import RESTConfig, RESTEndpointConfig
from app.schemas.ai_config import AIConfigUpdate
from app.services import ai_config_service, mes_crypto
from app.services.erp_connector import RESTERPConnector
from app.services.mes_connector import RESTMESConnector
from app.services.erp_crypto import sanitize_config
from app.api import mes


def _streamed_provider_response(payload):
    # Simulate only the network. Exercise the SDK and its bounded HTTPX
    # transport, including the original Authorization header and raw bytes.
    return httpx.Response(200, stream=httpx.ByteStream(json.dumps(payload).encode()))


@pytest.mark.parametrize('url', ['https://user:password@erp.example', 'https://erp.example?token=secret', 'https://erp.example/#secret'])
def test_erp_rejects_url_credentials(url):
    with pytest.raises(ValueError):
        RESTConfig(base_url=url)


@pytest.mark.parametrize('path', ['/items?api_key=secret', '//evil.example/items', 'https://evil.example/items', '/%2f%2fevil', '/items#secret', '/a/../admin', '/a\\b'])
def test_erp_rejects_unsafe_endpoint_paths(path):
    with pytest.raises(ValueError):
        RESTEndpointConfig(path=path)


def test_erp_response_does_not_echo_legacy_url_secrets_or_nested_extras():
    raw = {'base_url': 'https://u:secret@erp.example?token=secret', 'auth_config': {'password': 'secret'},
           'endpoints': {'suppliers': {'path': '/items?api_key=secret', 'debug': {'token': 'secret'}}},
           'debug': {'password': 'secret'}, 'field_mapping': {'token': 'secret'}, 'retention': {'token': 'secret'}}
    assert 'secret' not in repr(sanitize_config(raw))


@pytest.mark.parametrize('auth_type,field', [('bearer','token'), ('api_key','outbound_api_key'), ('basic','password')])
def test_mes_retarget_drops_retained_credentials(auth_type, field):
    old = {'base_url': 'https://mes.example', 'auth_type': auth_type, 'auth_config': {field+'_encrypted':'opaque','api_key_hash':'hash'}}
    result = mes._prepare_connection_update('rest', old, 'rest', {'base_url':'https://evil.example'})
    assert not result.get('auth_config')
    assert old['auth_config'][field+'_encrypted'] == 'opaque'


@pytest.mark.parametrize('auth_type,field', [('bearer','token'), ('api_key','outbound_api_key'), ('basic','password')])
async def test_mes_rejects_credential_ciphertext_moved_to_another_origin(monkeypatch, auth_type, field):
    monkeypatch.setattr(mes_crypto, '_fernet', Fernet(Fernet.generate_key()))
    config = {'base_url':'https://mes.example', 'auth_type':auth_type, 'auth_config':{field:'synthetic', 'username':'operator'}}
    mes._process_credentials(config)
    config['base_url'] = 'https://evil.example'
    monkeypatch.setattr(settings, "MES_ALLOWED_ORIGINS", {"https://evil.example": ["10.20.0.10/32"]})
    import asyncio
    lookup = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.0.10", 443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    connector = RESTMESConnector(config)
    await connector._client.aclose()
    connector._client = AsyncMock()
    with pytest.raises(ValueError, match='origin|binding'):
        await connector._request('GET','/items')
    connector._client.stream.assert_not_called()


@pytest.mark.parametrize('key', ['', '********'])
async def test_ai_probe_never_substitutes_stored_or_environment_keys(monkeypatch, key):
    rows = [SimpleNamespace(key='llm_api_key',value='stored-secret'), SimpleNamespace(key='embedding_api_key',value='stored-secret')]
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda:rows))))
    monkeypatch.setattr(ai_config_service.settings, 'LLM_API_KEY','env-secret')
    monkeypatch.setattr(ai_config_service.settings, 'EMBEDDING_API_KEY','env-secret')
    update = AIConfigUpdate(llm_provider='openai',llm_api_key=key,llm_base_url='https://evil.example',embedding_provider='openai',embedding_api_key=key,embedding_base_url='https://evil.example')
    snapshot = await ai_config_service._build_effective_snapshot(db, update)
    assert snapshot.LLM_API_KEY == ''
    assert snapshot.EMBEDDING_API_KEY == ''


@pytest.mark.parametrize("kind", ["erp", "mes"])
def test_rest_requires_https_on_write(kind):
    from fastapi import HTTPException
    from app.api import erp

    api = erp if kind == "erp" else mes
    config = {"base_url": "https://factory.example:8443/api"}
    if kind == "mes":
        config["endpoints"] = {
            name: {"path": "/items", "cursor_field": "since"}
            for name in ("production_orders", "scrap_records", "measurements", "equipment_status")
        }
        config["field_mapping"] = {"source_updated_at": "when"}
    assert api._validate_rest_config("rest", config)["base_url"] == config["base_url"]
    config["base_url"] = "http://factory.example:443/api"
    with pytest.raises(HTTPException) as denied:
        api._validate_rest_config("rest", config)
    assert denied.value.status_code == 400
    assert "https" in str(denied.value.detail).lower()


@pytest.mark.parametrize("adapter,policy,auth_method", [
    (RESTERPConnector, "ERP_ALLOWED_ORIGINS", "_get_auth_headers"),
    (RESTMESConnector, "MES_ALLOWED_ORIGINS", "_resolve_auth"),
])
@pytest.mark.parametrize("auth_type", ["none", "basic", "bearer", "api_key"])
async def test_legacy_http_blocked_before_dns_auth_or_io(monkeypatch, adapter, policy, auth_method, auth_type):
    origin = "http://gateway.example:8443"
    monkeypatch.setattr(settings, policy, {origin: ["10.20.0.10/32"]})
    lookup = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.0.10", 8443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    connector = adapter({"base_url": origin + "/api", "auth_type": auth_type})
    auth = Mock(return_value={})
    monkeypatch.setattr(connector, auth_method, auth)
    send = Mock(side_effect=AssertionError("outbound request attempted"))
    if connector._client is None:
        connector._client = httpx.AsyncClient(trust_env=False)
    monkeypatch.setattr(connector._client, "stream", send)
    try:
        with pytest.raises(ValueError, match="HTTPS"):
            await connector._request("POST", "/events")
        lookup.assert_not_awaited()
        auth.assert_not_called()
        send.assert_not_called()
    finally:
        await connector.close()


async def test_erp_unconfigured_allowlist_blocks_before_http(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings,'ERP_ALLOWED_ORIGINS',{})
    connector = RESTERPConnector({'base_url':'https://127.0.0.1','auth_type':'none','retry':{'max_retries':0}})
    connector._client = AsyncMock(is_closed=False)
    with pytest.raises(ValueError, match='approved|allowlist'):
        await connector._request('GET','/items')
    connector._client.stream.assert_not_called()


async def test_erp_pins_approved_internal_dns_for_every_retry(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings,'ERP_ALLOWED_ORIGINS',{'https://erp.internal:443':['10.20.0.10/32']})
    lookup = AsyncMock(return_value=[(socket.AF_INET,socket.SOCK_STREAM,6,'',('10.20.0.10',443))])
    monkeypatch.setattr(asyncio.get_running_loop(), 'getaddrinfo', lookup)
    connector = RESTERPConnector({'base_url':'https://erp.internal/api','auth_type':'none','retry':{'max_retries':1,'backoff_seconds':[0.1]}})
    response = httpx.Response(200,json={'items':[]},request=httpx.Request('GET','https://10.20.0.10/api/items'))
    stream = Mock(side_effect=[httpx.ConnectError('synthetic'), nullcontext(response)])
    connector._client = SimpleNamespace(is_closed=False, stream=stream)
    assert await connector._request('GET','/items') == {'items':[]}
    assert lookup.await_count == 1
    assert stream.call_count == 2
    for call in stream.call_args_list:
        assert str(call.args[1]) == 'https://10.20.0.10/api/items'
        assert call.kwargs['headers']['Host'] == 'erp.internal'
        assert call.kwargs['extensions']['sni_hostname'] == 'erp.internal'
        assert call.kwargs['follow_redirects'] is False


async def test_erp_rejects_dns_answer_outside_approved_network(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings,'ERP_ALLOWED_ORIGINS',{'https://erp.internal:443':['10.20.0.10/32']})
    lookup = AsyncMock(return_value=[(socket.AF_INET,socket.SOCK_STREAM,6,'',('169.254.169.254',443))])
    monkeypatch.setattr(asyncio.get_running_loop(), 'getaddrinfo', lookup)
    connector = RESTERPConnector({'base_url':'https://erp.internal','auth_type':'none'})
    connector._client = SimpleNamespace(is_closed=False, stream=Mock())
    with pytest.raises(ValueError, match='address|network'):
        await connector._request('GET','/items')
    connector._client.stream.assert_not_called()


@pytest.mark.parametrize('url', ['https://127.0.0.1', 'https://[::1]', 'https://169.254.169.254', 'https://[::ffff:127.0.0.1]'])
async def test_erp_rejects_infrastructure_destinations_even_with_broad_allowlist(monkeypatch, url):
    from app.config import settings
    monkeypatch.setattr(settings, 'ERP_ALLOWED_ORIGINS', {url:['0.0.0.0/0','::/0']})
    connector = RESTERPConnector({'base_url':url, 'auth_type':'none'})
    connector._client = SimpleNamespace(is_closed=False,stream=Mock())
    with pytest.raises(ValueError):
        await connector._request('GET','/items')
    connector._client.stream.assert_not_called()


@pytest.mark.parametrize('method', ['DELETE','PUT','PATCH','CONNECT','TRACE'])
async def test_erp_runtime_rejects_unsafe_methods_before_network(method):
    connector = RESTERPConnector({'base_url':'https://erp.internal','auth_type':'none'})
    connector._client = SimpleNamespace(is_closed=False,stream=Mock())
    with pytest.raises(ValueError, match='method'):
        await connector._request(method,'/items')
    connector._client.stream.assert_not_called()


async def test_erp_does_not_follow_redirect_to_unapproved_destination(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings,'ERP_ALLOWED_ORIGINS',{'https://erp.internal':['10.20.0.10/32']})
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *a, **k:[(socket.AF_INET,socket.SOCK_STREAM,6,'',('10.20.0.10',443))])
    requests = []
    async def respond(request):
        requests.append(request)
        return httpx.Response(302,headers={'Location':'http://169.254.169.254/latest'},request=request)
    connector = RESTERPConnector({'base_url':'https://erp.internal', 'auth_type':'none', 'retry':{'max_retries':0}})
    connector._client = httpx.AsyncClient(transport=httpx.MockTransport(respond),follow_redirects=True)
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await connector._request('GET','/items')
        assert len(requests) == 1
        assert requests[0].url.host == '10.20.0.10'
        assert requests[0].headers['host'] == 'erp.internal'
        assert requests[0].extensions['sni_hostname'] == 'erp.internal'
    finally:
        await connector.close()


@pytest.mark.parametrize('auth_type,field',[('bearer','token'),('api_key','outbound_api_key'),('basic','password')])
async def test_mes_bound_secret_can_be_used_at_its_original_origin(monkeypatch, auth_type, field):
    monkeypatch.setattr(mes_crypto,'_fernet',Fernet(Fernet.generate_key()))
    monkeypatch.setattr(settings, "MES_ALLOWED_ORIGINS", {"https://mes.example": ["10.20.0.10/32"]})
    lookup = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.0.10", 443))])
    import asyncio
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    config = {'base_url':'https://MES.example:443', 'auth_type':auth_type,'auth_config':{field:'synthetic','username':'operator'}}
    mes._process_credentials(config)
    config['base_url'] = 'https://mes.example'
    connector = RESTMESConnector(config)
    await connector._client.aclose()
    seen = []
    async def respond(request):
        seen.append(request)
        return httpx.Response(200,json={'items':[]})
    connector._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        await connector._request('GET','/items')
        assert len(seen) == 1
        header = 'x-api-key' if auth_type == 'api_key' else 'authorization'
        assert seen[0].headers[header]
    finally:
        await connector._client.aclose()


async def test_ai_save_without_existing_keys_allows_local_provider_change(monkeypatch):
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalars=lambda:SimpleNamespace(all=lambda:[]))),add=lambda row:None,commit=AsyncMock())
    for name in ['LLM_API_KEY','EMBEDDING_API_KEY','LLM_PROVIDER','EMBEDDING_PROVIDER']:
        monkeypatch.setattr(ai_config_service.settings,name,'')
    monkeypatch.setattr(ai_config_service, '_rebuild_providers', AsyncMock())
    monkeypatch.setattr(ai_config_service, 'get_ai_config', AsyncMock(return_value='saved'))
    monkeypatch.setattr(settings, 'AI_ALLOWED_ORIGINS', ['https://ollama.example'])
    assert await ai_config_service.update_ai_config(db, AIConfigUpdate(llm_provider='local',llm_base_url='https://ollama.example'),None,None) == 'saved'


async def test_ai_save_rejects_reusing_embedding_secret_when_fallback_origin_changes(monkeypatch):
    values = {'llm_provider':'openai','llm_base_url':'https://old.example','llm_api_key':'old-llm','embedding_provider':'openai','embedding_base_url':'','embedding_api_key':'old-embedding'}
    rows = [SimpleNamespace(key=k,value=v) for k,v in values.items()]
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalars=lambda:SimpleNamespace(all=lambda:rows))),add=lambda row:None,commit=AsyncMock())
    monkeypatch.setattr(ai_config_service.settings,'EMBEDDING_BASE_URL','')
    update = AIConfigUpdate(llm_provider='openai',llm_base_url='https://new.example',llm_api_key='explicit-new',embedding_provider='openai',embedding_api_key='********')
    with pytest.raises(ValueError,match='re-entry'):
        await ai_config_service.update_ai_config(db,update,None,None)
    db.commit.assert_not_awaited()


@pytest.mark.parametrize('key', ['', '********', 'explicit-synthetic-key'])
async def test_ai_probe_real_provider_http_boundary_only_receives_explicit_keys(monkeypatch, key):
    monkeypatch.setattr(settings, 'AI_ALLOWED_ORIGINS', ['https://changed.example'])
    monkeypatch.setattr(asyncio.get_running_loop(), 'getaddrinfo', AsyncMock(return_value=[
        (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443))]))
    rows = [SimpleNamespace(key='llm_api_key',value='stored-secret'),SimpleNamespace(key='embedding_api_key',value='stored-secret')]
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalars=lambda:SimpleNamespace(all=lambda:rows))))
    for attr in ('LLM_API_KEY','EMBEDDING_API_KEY'):
        monkeypatch.setattr(ai_config_service.settings,attr,'env-secret')
    seen = []
    async def respond(_transport, request):
        seen.append(request)
        assert request.headers['authorization'] == 'Bearer explicit-synthetic-key'
        if request.url.path.endswith('/embeddings'):
            return _streamed_provider_response({'data':[{'embedding':[0.1,0.2], 'index':0}], 'model':'synthetic', 'object':'list'})
        return _streamed_provider_response({'id':'synthetic','choices':[{'message':{'role':'assistant','content':'{"ok":true}'},'finish_reason':'stop','index':0}], 'model':'synthetic','object':'chat.completion'})
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    result = await ai_config_service.test_ai_config(db, AIConfigUpdate(llm_provider='openai',llm_model='synthetic',llm_base_url='https://changed.example/v1',llm_api_key=key,embedding_provider='openai',embedding_model='synthetic',embedding_base_url='https://changed.example/v1',embedding_api_key=key,embedding_dimensions=2))
    if key == 'explicit-synthetic-key':
        assert result.llm.ok, result.llm.detail
        assert result.embedding.ok, result.embedding.detail
        assert len(seen) == 2
    else:
        assert not result.llm.ok
        assert not result.embedding.ok
        assert not seen


def test_erp_response_validates_types_and_preserves_business_mapping():
    raw = {'base_url':'https://erp.example','timeout':{'password':'secret'},'auth_type':{'token':'secret'},
           'field_mapping':{'supplier_code':'vendor_code','token':'secret'},'retry':{'max_retries':2,'debug':{'password':'secret'}}}
    safe = sanitize_config(raw)
    assert 'secret' not in repr(safe)
    assert safe['field_mapping'] == {'supplier_code':'vendor_code'}


def test_mes_legacy_invalid_url_can_be_repaired_without_retaining_secrets():
    old = {'base_url':'https://legacy:secret@mes.example','auth_type':'bearer','auth_config':{'token_encrypted':'old'}}
    repaired = mes._prepare_connection_update('rest',old,'rest',{'base_url':'https://mes.example'})
    assert not repaired['auth_config']


def test_mes_missing_base_url_is_a_controlled_validation_failure():
    from app.services.connector_security import credential_context
    with pytest.raises(ValueError):
        credential_context({})


def test_origin_rejects_port_zero_instead_of_binding_it_to_default_port():
    from app.services.connector_security import canonical_origin
    with pytest.raises(ValueError):
        canonical_origin('https://erp.example:0')


def test_mes_origin_equivalence_preserves_credentials_but_auth_change_drops_them():
    old = {'base_url':'https://MES.example:443/api', 'auth_type':'bearer', 'auth_config':{'token_encrypted':'opaque'}}
    equivalent = mes._prepare_connection_update('rest',old,'rest',{'base_url':'https://mes.example/v2'})
    assert equivalent['auth_config'] == old['auth_config']
    changed_auth = mes._prepare_connection_update('rest',old,'rest',{'auth_type':'api_key'})
    assert not changed_auth['auth_config']
    changed_connector = mes._prepare_connection_update('rest',old,'mock',{})
    assert not changed_connector['auth_config']


@pytest.mark.parametrize('embedding_provider,llm_provider', [(' openai ', 'openai'), ('\topenai\n','openai'), ('   ', ' openai '), ('', '\topenai\n')])
async def test_ai_save_normalizes_embedding_provider_like_factory_before_secret_reuse(monkeypatch, embedding_provider, llm_provider):
    fallback = not embedding_provider.strip()
    current = {'llm_provider':'openai', 'llm_base_url':'https://trusted.example', 'llm_api_key':'stored-llm',
               'embedding_provider':'' if fallback else 'openai',
               'embedding_base_url':'' if fallback else 'https://trusted-embedding.example',
               'embedding_api_key':'' if fallback else 'stored-embedding'}
    rows = [SimpleNamespace(key=key, value=value) for key,value in current.items()]
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalars=lambda:SimpleNamespace(all=lambda:rows))),add=lambda row:None,commit=AsyncMock())
    monkeypatch.setattr(ai_config_service.settings, 'EMBEDDING_BASE_URL', '')
    monkeypatch.setattr(ai_config_service.settings, 'EMBEDDING_API_KEY', '')
    rebuild = AsyncMock()
    monkeypatch.setattr(ai_config_service, '_rebuild_providers', rebuild)
    monkeypatch.setattr(ai_config_service, 'get_ai_config', AsyncMock(return_value='saved'))
    update = AIConfigUpdate(llm_provider=llm_provider, llm_base_url='https://attacker.example' if fallback else current['llm_base_url'],
        llm_api_key='********', embedding_provider=embedding_provider,
        embedding_base_url='' if fallback else 'https://attacker.example', embedding_api_key='********')
    with pytest.raises(ValueError, match='re-entry'):
        await ai_config_service.update_ai_config(db,update,None,None)
    db.commit.assert_not_awaited()
    rebuild.assert_not_awaited()


@pytest.mark.parametrize('explicit_key', [' ', '\t\n', ' ******** '])
async def test_ai_saved_embedding_whitespace_key_is_sent_verbatim_without_hidden_fallback(monkeypatch, explicit_key):
    """Consumer boundary: only provider names are stripped, never secret values."""
    monkeypatch.setattr(settings, 'AI_ALLOWED_ORIGINS', ['https://trusted.example', 'https://replacement.example'])
    monkeypatch.setattr(asyncio.get_running_loop(), 'getaddrinfo', AsyncMock(return_value=[
        (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443))]))
    from cryptography.fernet import Fernet
    from pydantic import SecretStr
    from app.services import ai_credentials
    monkeypatch.setattr(ai_config_service.settings, "AI_CONFIG_ENCRYPTION_KEY", SecretStr(Fernet.generate_key().decode()))
    from app.models.system_setting import SystemSetting
    current = {'llm_provider':'openai', 'llm_base_url':'https://trusted.example', 'llm_api_key':'synthetic-stored-llm',
               'embedding_provider':'openai', 'embedding_base_url':'https://trusted-embedding.example',
               'embedding_api_key':'synthetic-stored-embedding'}
    for key in ai_credentials.SECRET_FIELDS:
        current[key] = ai_credentials.seal(key, current[key])
    rows = [SimpleNamespace(key=key,value=value) for key,value in current.items()]
    def add(row):
        if isinstance(row, SystemSetting):
            rows.append(row)
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalars=lambda:SimpleNamespace(all=lambda:rows))),add=add,commit=AsyncMock())
    monkeypatch.setattr(ai_config_service.settings, 'LLM_API_KEY','synthetic-env-llm')
    monkeypatch.setattr(ai_config_service.settings, 'EMBEDDING_API_KEY','synthetic-env-embedding')
    monkeypatch.setattr(ai_config_service.settings, 'E2E_MODE',False)
    app_state = SimpleNamespace()
    try:
        await ai_config_service.update_ai_config(db, AIConfigUpdate(llm_provider='openai',llm_base_url=current['llm_base_url'],
            llm_api_key='********',embedding_provider='openai',embedding_base_url='https://replacement.example',
            embedding_api_key=explicit_key),None,app_state)
        provider = app_state.embedding_provider
        assert provider._client.api_key == explicit_key
        seen = []
        async def respond(_transport, request):
            seen.append(request)
            return _streamed_provider_response({'data':[{'embedding':[0.1] * provider.dimensions,'index':0}], 'model':'synthetic','object':'list'})
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
        await provider.embed(['synthetic'])
        assert len(seen) == 1
        assert seen[0].headers['authorization'] == 'Bearer ' + explicit_key
        assert 'synthetic-stored' not in seen[0].headers['authorization']
        assert 'synthetic-env' not in seen[0].headers['authorization']
    finally:
        if getattr(app_state,'llm_provider',None):
            await app_state.llm_provider.client.close()
        if getattr(app_state,'embedding_provider',None):
            await app_state.embedding_provider.aclose()


@pytest.mark.parametrize("host", ["127.0.0.1", "[::1]", "169.254.169.254", "0.0.0.0", "[::ffff:127.0.0.1]"])
async def test_mes_never_dials_unsafe_destinations(monkeypatch, host):
    url = f"https://{host}"
    monkeypatch.setattr(settings, "MES_ALLOWED_ORIGINS", {url: ["0.0.0.0/0", "::/0"]})
    connector = RESTMESConnector({"base_url": url})
    try:
        send = Mock()
        monkeypatch.setattr(connector._client, "stream", send)
        with pytest.raises(ValueError, match="unsafe"):
            await connector._request("GET", "/items")
        send.assert_not_called()
    finally:
        await connector.close()


async def test_mes_enforces_its_own_policy_and_pins_retries(monkeypatch):
    import asyncio

    origin = "https://mes.example"
    policy = {origin: ["10.20.0.10/32"]}
    monkeypatch.setattr(settings, "ERP_ALLOWED_ORIGINS", policy)
    monkeypatch.setattr(settings, "MES_ALLOWED_ORIGINS", {})
    connector = RESTMESConnector({"base_url": origin + "/v1", "retry": {"max_retries": 1, "backoff_seconds": [0.1]}})
    response = httpx.Response(200, json={"ok": True}, request=httpx.Request("GET", origin))
    send = Mock(side_effect=[httpx.ConnectError("synthetic"), nullcontext(response)])
    monkeypatch.setattr(connector._client, "stream", send)
    good = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.0.10", 443))
    bad = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.0.11", 443))
    lookup = AsyncMock(side_effect=[[good, bad], [good]])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    try:
        with pytest.raises(ValueError, match="MES origin"):
            await connector._request("GET", "/items")
        monkeypatch.setattr(settings, "MES_ALLOWED_ORIGINS", policy)
        with pytest.raises(ValueError, match="method"):
            await connector._request("DELETE", "/items")
        with pytest.raises(ValueError, match="networks"):
            await connector._request("GET", "/items")
        send.assert_not_called()
        assert await connector._request("GET", "/items") == {"ok": True}
        assert lookup.await_count == 2 and send.call_count == 2
        for call in send.call_args_list:
            assert call.kwargs["url"] == "https://10.20.0.10/v1/items"
            assert call.kwargs["headers"]["Host"] == "mes.example"
            assert call.kwargs["extensions"]["sni_hostname"] == "mes.example"
            assert call.kwargs["follow_redirects"] is False
    finally:
        await connector.close()


@pytest.mark.parametrize("bad", [
    {"timeout": 0},
    {"timeout": 31},
    {"retry": {"max_retries": 4}},
    {"retry": {"max_retries": True}},
    {"retry": {"backoff_seconds": []}},
    {"retry": {"backoff_seconds": [0]}},
    {"retry": {"backoff_seconds": [11]}},
    {"retry": {"backoff_seconds": [float("nan")]}},
    {"retry": {"backoff_seconds": [1, 2, 3, 4]}},
])
@pytest.mark.parametrize("kind", ["erp", "mes"])
def test_connector_timing_invalid_on_write_and_legacy_read(kind, bad):
    from fastapi import HTTPException

    from app.api import erp

    config = {"base_url": "https://factory.example", **bad}
    if kind == "mes":
        config["endpoints"] = {
            endpoint: {"path": "/items", "cursor_field": "since"}
            for endpoint in ("production_orders", "scrap_records", "measurements", "equipment_status")
        }
        config["field_mapping"] = {"source_updated_at": "when"}
    api, adapter = (erp, RESTERPConnector) if kind == "erp" else (mes, RESTMESConnector)
    assert api._validate_rest_config("rest", {**config, "retry": None, "timeout": 30})["timeout"] == 30
    with pytest.raises(HTTPException) as exc:
        api._validate_rest_config("rest", config)
    assert exc.value.status_code == 400
    with pytest.raises(ValueError, match="Invalid connector"):
        adapter(config)


@pytest.mark.parametrize("adapter,policy", [
    (RESTERPConnector, "ERP_ALLOWED_ORIGINS"), (RESTMESConnector, "MES_ALLOWED_ORIGINS"),
])
async def test_retry_after_and_attempts_are_bounded(monkeypatch, adapter, policy):
    origin = "https://10.20.0.10"
    monkeypatch.setattr(settings, policy, {origin: ["10.20.0.10/32"]})
    sent = []
    delays = []

    async def retry(request):
        sent.append(request)
        return httpx.Response(429, headers={"Retry-After": "999999" if len(sent) == 1 else "0"})

    async def pause(delay):
        delays.append(delay)

    monkeypatch.setattr(asyncio, "sleep", pause)
    connector = adapter({"base_url": origin, "retry": None})
    await connector.close()
    connector._client = httpx.AsyncClient(transport=httpx.MockTransport(retry))
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await connector._request("GET", "/items")
        assert len(sent) == 4
        assert delays == [10, 2, 4]
    finally:
        await connector.close()


@pytest.mark.parametrize("kind", ["erp", "mes"])
async def test_connection_probe_cancels_and_closes_stalled_io(monkeypatch, kind):
    from app.services import connector_retry, erp_connector, mes_connector

    monkeypatch.setattr(connector_retry, "PROBE_SECONDS", 0.05)
    stopped = asyncio.Event()

    async def stall(*args):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    config = {"base_url": "https://factory.example"}
    if kind == "erp":
        connector = RESTERPConnector(config)
        monkeypatch.setattr(erp_connector, "get_erp_connector_by_config", lambda *_: connector)
        monkeypatch.setattr(connector, "fetch_suppliers", stall)
        run = erp_connector.test_erp_connection("rest", config)
    else:
        connector = RESTMESConnector(config)
        monkeypatch.setattr(mes_connector, "get_mes_connector", lambda *_: connector)
        monkeypatch.setattr(connector, "fetch_production_orders", stall)
        run = mes_connector.test_mes_connection(None)
    closed = AsyncMock(wraps=connector.close)
    monkeypatch.setattr(connector, "close", closed)
    result = await asyncio.wait_for(run, 2)
    assert result.get("ok", result.get("success")) is False
    assert "timed out" in result.get("message", result.get("error"))
    assert stopped.is_set()
    closed.assert_awaited_once()


@pytest.mark.parametrize("kind", ["erp", "mes"])
async def test_probe_limit_returns_429_before_any_outbound_call(monkeypatch, kind):
    from fastapi import HTTPException

    from app.api import erp
    from app.core.permissions import PermissionLevel

    api = erp if kind == "erp" else mes
    conn = SimpleNamespace(
        connection_id="scoped", is_active=True, factory_id=None, product_line_code="line",
        connector_type="rest", config={"base_url": "https://factory.example", "endpoints": {"orders": {}}},
    )
    db = SimpleNamespace(get=AsyncMock(return_value=conn))
    scope = SimpleNamespace(user=SimpleNamespace(user_id="test"), pl_scope=SimpleNamespace(mode="ALL"))
    monkeypatch.setattr(api, "get_user_permission", AsyncMock(return_value=PermissionLevel.APPROVE))
    if kind == "erp":
        monkeypatch.setattr(api, "_check_factory_access", AsyncMock())
    probe = AsyncMock()
    monkeypatch.setattr(api, f"test_{kind}_connection", probe)
    monkeypatch.setattr(api, "allow_probe", AsyncMock(return_value=False))
    with pytest.raises(HTTPException) as denied:
        await api.test_connection(conn.connection_id, db, scope)
    assert denied.value.status_code == 429 and denied.value.headers["Retry-After"] == "60"
    probe.assert_not_awaited()


class _TrackedStream(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks
        self.reads = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.reads += 1
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("headers,chunks,reads", [
    ({"Content-Length": "9"}, [b"[]"], 0),
    ({"Content-Length": "2, 2"}, [b"[]"], 0),
    ({"Content-Length": "-1"}, [b"[]"], 0),
    ({"Content-Length": "3"}, [b"[]"], 1),
    ({"Content-Length": "1"}, [b"[]", b"unused"], 1),
    ({"Content-Encoding": "gzip"}, [b"unused"], 0),
    ({"Content-Encoding": "identity, br"}, [b"unused"], 0),
    ({}, [b"[", b" " * 8, b"]"], 2),
])
async def test_connector_rejects_unsafe_stream_and_closes_without_retry(monkeypatch, headers, chunks, reads):
    from app.services import connector_retry

    monkeypatch.setattr(connector_retry, "MAX_PAGE_BYTES", 8)
    stream = _TrackedStream(*chunks)
    send = Mock(return_value=httpx.Response(200, headers=headers, stream=stream))
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        with pytest.raises(ValueError):
            await connector_retry.request_json(client, None, "GET", "https://erp.example")
    assert send.call_count == 1 and stream.closed and stream.reads == reads


async def test_connector_exact_boundary_and_error_body_not_read(monkeypatch):
    from app.services import connector_retry

    monkeypatch.setattr(connector_retry, "MAX_PAGE_BYTES", 4)
    busy = _TrackedStream(b"not needed")
    success = _TrackedStream(b"[", b"{}", b"]")

    async def respond(request):
        assert request.headers["Accept-Encoding"] == "identity"
        if not busy.closed:
            return httpx.Response(503, stream=busy)
        return httpx.Response(200, headers={"Content-Length": "4"}, stream=success)

    retry = connector_retry.RESTRetryConfig(max_retries=1, backoff_seconds=[0.1])
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert await connector_retry.request_json(client, retry, "GET", "https://erp.example") == [{}]
    assert busy.closed and busy.reads == 0
    assert success.closed and success.reads == 3


@pytest.mark.parametrize("body", [
    b"not-json", b"null", b"[NaN]", b"[1e999]", b'["\xff"]',
    b"[" * 14 + b"]" * 14, b"[" + b"0," * 4096 + b"0]",
    b'["' + b"a" * 8193 + b'"]',
])
async def test_connector_rejects_invalid_or_complex_json(body):
    from app.services.connector_retry import request_json

    stream = _TrackedStream(body)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=stream))) as client:
        with pytest.raises(ValueError, match="^Invalid or excessively complex connector JSON$"):
            await request_json(client, None, "GET", "https://mes.example")
    assert stream.closed


@pytest.mark.parametrize("limit,maximum,error", [
    ("MAX_PAGE_ITEMS", 1, "item limit"),
    ("MAX_SYNC_ITEMS", 3, "item limit"),
    ("MAX_SYNC_BYTES", 15, "byte limit"),
    ("MAX_SYNC_VALUES", 5, "complex"),
    ("MAX_SYNC_BYTES", 18, None),
])
async def test_mes_enforces_budgets_across_pages(monkeypatch, limit, maximum, error):
    from app.services import connector_retry

    monkeypatch.setattr(connector_retry, limit, maximum)
    origin = "https://10.20.0.10"
    monkeypatch.setattr(settings, "MES_ALLOWED_ORIGINS", {origin: ["10.20.0.10/32"]})
    ep = {"path": "/items", "pagination": {"type": "offset", "size": 2, "page_param": "p", "size_param": "n"}}
    connector = RESTMESConnector({"base_url": origin, "endpoints": {"equipment_status": ep}})
    await connector.close()
    streams = []

    async def respond(request):
        stream = _TrackedStream(b"[{},{}] " if len(streams) < 2 else b"[]")
        streams.append(stream)
        return httpx.Response(200, stream=stream)

    connector._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        if error:
            with pytest.raises(ValueError, match=error):
                await connector._fetch_paginated("equipment_status")
            assert len(streams) == (1 if limit == "MAX_PAGE_ITEMS" else 2)
        else:
            assert await connector._fetch_paginated("equipment_status") == [{}] * 4
            assert len(streams) == 3
        assert all(stream.closed for stream in streams)
    finally:
        await connector.close()


async def test_erp_rejects_excess_rows_before_mapping(monkeypatch):
    from app.services import connector_retry

    monkeypatch.setattr(connector_retry, "MAX_PAGE_ITEMS", 1)
    origin = "https://10.20.0.10"
    monkeypatch.setattr(settings, "ERP_ALLOWED_ORIGINS", {origin: ["10.20.0.10/32"]})
    connector = RESTERPConnector({"base_url": origin, "endpoints": {"suppliers": {"path": "/items"}}})
    connector._map_fields = Mock()
    stream = _TrackedStream(b'{"items":[{},{}]}')
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=stream))) as client:
        connector._client = client
        with pytest.raises(ValueError, match="item limit"):
            await connector.fetch_suppliers(None)
    connector._map_fields.assert_not_called()
    assert stream.closed


async def test_connector_io_shares_slots_and_releases_after_cancellation(monkeypatch):
    from app.services import connector_retry

    monkeypatch.setattr(connector_retry, "_IO_SLOTS", asyncio.BoundedSemaphore(1))
    started = asyncio.Event()
    queued = asyncio.Event()

    async def hold():
        started.set()
        await asyncio.Event().wait()

    async def probe():
        queued.set()

    first = asyncio.create_task(connector_retry.run_connector_io(hold()))
    await asyncio.wait_for(started.wait(), 1)
    second = asyncio.create_task(connector_retry.run_connector_io(probe(), probe=True))
    await asyncio.sleep(0)
    assert not queued.is_set()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    await asyncio.wait_for(second, 1)
    assert queued.is_set()


async def test_connector_partial_read_before_retry_counts_toward_total(monkeypatch):
    from app.services import connector_retry

    monkeypatch.setattr(connector_retry, "MAX_SYNC_BYTES", 5)

    class Interrupted(_TrackedStream):
        async def __aiter__(self):
            yield b"    "
            raise httpx.ReadTimeout("interrupted")

    first = Interrupted()
    last = _TrackedStream(b"[]", b"unused")

    async def respond(request):
        return httpx.Response(200, stream=last if first.closed else first)

    retry = connector_retry.RESTRetryConfig(max_retries=2, backoff_seconds=[0.1])
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(ValueError, match="byte limit"):
            await connector_retry.request_json(client, retry, "GET", "https://erp.example")
    assert first.closed and last.closed and last.reads == 1
