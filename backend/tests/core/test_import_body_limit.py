"""Pure ASGI regressions for pre-parser API body limits."""
import json
from pathlib import Path

import pytest
from fastapi import FastAPI, File, UploadFile
from starlette import formparsers

PATHS = ["/api/suppliers/import", "/api/iqc/materials/import",
    "/api/spc/inspection-characteristics/5b032ecd-41ce-4914-a3d4-443ccf01cbe0/samples/import"]


async def request(app, path, chunks, *, headers=(), method="POST"):
    messages = []
    consumed = []
    iterator = iter(chunks)
    async def receive():
        try:
            chunk = next(iterator)
        except StopIteration:
            return {"type": "http.disconnect"}
        consumed.append(len(chunk))
        return {"type": "http.request", "body": chunk, "more_body": len(consumed) < len(chunks)}
    async def send(message):
        messages.append(message)
    scope = {"type": "http", "asgi": {"version": "3.0"}, "method": method, "scheme": "http",
        "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"",
        "server": ("test", 80), "client": ("test", 1), "headers": list(headers)}
    await app(scope, receive, send)
    return messages, consumed


def middleware(app, limit):
    from app.core.import_body_limit import ImportBodyLimitMiddleware
    return ImportBodyLimitMiddleware(app, max_body_bytes=limit)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_declared_oversize_is_rejected_before_body_or_downstream(path):
    async def downstream(*_args):
        pytest.fail("oversize request reached downstream")
    messages, consumed = await request(middleware(downstream, 8), path, [b"unused"], headers=[(b"content-length", b"9")])
    assert consumed == []
    assert [m["status"] for m in messages if m["type"] == "http.response.start"] == [413]


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [None, b"1"])
@pytest.mark.parametrize(("method", "path", "code"), [
    ("POST", PATHS[0], "IMPORT_BODY_LIMIT"),
    ("PUT", "/api/ppap/p/elements/e/evidence", "REQUEST_BODY_LIMIT"),
])
async def test_chunked_or_false_length_upload_stops_before_spooling_entire_body(monkeypatch, declared, method, path, code):
    app = FastAPI()
    reached = []
    @app.api_route(path, methods=[method])
    async def upload(file: UploadFile = File(...)):
        reached.append(True)
        return {"size": len(await file.read())}
    files = []
    original = formparsers.SpooledTemporaryFile
    def observe_spool(*args, **kwargs):
        file = original(*args, **kwargs)
        files.append(file)
        return file
    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", observe_spool)
    prefix = b'--boundary\r\nContent-Disposition: form-data; name="file"; filename="file.xlsx"\r\n\r\n'
    headers = [(b"content-type", b"multipart/form-data; boundary=boundary")]
    if declared is not None:
        headers.append((b"content-length", declared))
    monkeypatch.setattr("app.core.import_body_limit.MAX_IMPORT_BODY_BYTES", len(prefix) + 16)
    messages, consumed = await request(
        middleware(app, len(prefix) + 16), path, [prefix, b"a" * 8, b"b" * 32, b"never-read" * 1000],
        headers=headers, method=method,
    )
    assert [m["status"] for m in messages if m["type"] == "http.response.start"] == [413]
    assert len(consumed) == 3
    assert reached == []
    assert files and all(file.closed for file in files)
    body = b"".join(m.get("body", b"") for m in messages)
    assert json.loads(body)["detail"] == code


@pytest.mark.asyncio
async def test_api_budget_is_independent_of_excel_limit():
    async def downstream(scope, receive, send):
        assert len((await receive())["body"]) == 100
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})
    messages, _ = await request(middleware(downstream, 8), "/api/other", [b"x" * 100], headers=[(b"content-length", b"100")])
    assert messages[0]["status"] == 200


def test_main_registers_pre_parser_import_guard():
    from app.main import app
    assert "ImportBodyLimitMiddleware" in {entry.cls.__name__ for entry in app.user_middleware}


@pytest.mark.parametrize("filename", ["Caddyfile", "preview-Caddyfile", "production-edge-Caddyfile", "r6-preview/Caddyfile"])
def test_caddy_import_routes_have_request_body_budget(filename):
    config = (Path(__file__).resolve().parents[3] / "deploy" / filename).read_text()
    assert "request_body /api/*" in config and "max_size 21037056" in config
    assert "request_body @ordinary_api" in config and "max_size 2097152" in config
    assert "/api/ppap/*/elements/*/evidence" in config
    assert "request_body @excel_imports" in config
    assert "max_size 10551296" in config
    assert "/api/suppliers/import" in config and "/api/iqc/materials/import" in config
    assert "/api/spc/inspection-characteristics/*/samples/import" in config


@pytest.mark.asyncio
async def test_valid_bounded_multipart_upload_reaches_endpoint():
    app = FastAPI()
    @app.post(PATHS[0])
    async def upload(file: UploadFile = File(...)):
        return {"size": len(await file.read())}
    content = (b'--boundary\r\nContent-Disposition: form-data; name="file"; filename="safe.xlsx"\r\n\r\n'
        b'clean\r\n--boundary--\r\n')
    messages, consumed = await request(middleware(app, len(content)), PATHS[0], [content],
        headers=[(b"content-type", b"multipart/form-data; boundary=boundary")])
    assert messages[0]["status"] == 200
    assert json.loads(messages[1]["body"]) == {"size": 5}
    assert consumed == [len(content)]


@pytest.mark.parametrize(("method", "path", "limit"), [
    ("PUT", "/api/ppap/p/elements/e/evidence/", 10551296),
    ("POST", "/api/erp/ingest", 1048576),
    ("POST", "/api/mes/ingest", 1048576),
    ("POST", "/api/agent/tasks/t/attachments", 21037056),
    ("PUT", "/api/fmea/doc", 3145728),
    ("PATCH", "/api/example", 2097152),
    ("DELETE", "/api/example", 2097152),
    ("POST", "/api/example", 2097152),
])
async def test_all_routes_reject_oversize_before_parsing(method, path, limit):
    async def downstream(*_args):
        pytest.fail("unexpected parser invocation")

    messages, consumed = await request(
        middleware(downstream, 8), path, [b"unused"], method=method,
        headers=[(b"content-length", str(limit + 1).encode())],
    )
    assert not consumed and messages[0]["status"] == 413


@pytest.mark.parametrize("header", [None, b"1", b"8"])
@pytest.mark.parametrize("content_type", [b"application/json", b"application/x-www-form-urlencoded"])
async def test_stream_budget_prevents_handler_and_stops_reading(monkeypatch, header, content_type):
    from fastapi import Request

    monkeypatch.setattr("app.core.import_body_limit.MAX_API_BYTES", 8)
    app = FastAPI()
    reached = []

    @app.patch("/api/example")
    async def handler(req: Request):
        if content_type == b"application/json":
            await req.json()
        else:
            await req.form()
        reached.append(True)

    headers = [(b"content-type", content_type)]
    if header:
        headers.append((b"content-length", header))
    messages, consumed = await request(
        middleware(app, 8), "/api/example", [b"12345678", b"9", b"unread"],
        method="PATCH", headers=headers,
    )
    assert not reached and consumed == [8, 1]
    assert [m["status"] for m in messages if "status" in m] == [413]
    assert json.loads(messages[-1]["body"]) == {"detail": "REQUEST_BODY_LIMIT"}


async def test_json_at_budget_is_accepted(monkeypatch):
    monkeypatch.setattr("app.core.import_body_limit.MAX_API_BYTES", 7)
    app = FastAPI()

    @app.post("/api/example")
    async def handler(payload: dict):
        return payload

    messages, _ = await request(
        middleware(app, 8), "/api/example", [b'{"x":', b'1}'], headers=[(b"content-type", b"application/json")],
    )
    assert messages[0]["status"] == 200 and json.loads(messages[-1]["body"]) == {"x": 1}


def test_connector_batches_and_raw_data_are_bounded():
    from pydantic import ValidationError

    from app.schemas.erp import ERPIngestRequest
    from app.schemas.mes import MESIngestMeasurement

    erp = dict(data_type="customers", connection_id="example")
    assert len(ERPIngestRequest(**erp, items=[{}] * 500).items) == 500
    deep = {}
    for _ in range(13):
        deep = {"x": deep}
    for items in ([{}] * 501, [deep], [{"name": "x" * 8193}], [{"attrs": [1] * 4097}]):
        with pytest.raises(ValidationError):
            ERPIngestRequest(**erp, items=items)
    mes = dict(data_type="measurement", external_id="test", ic_code="test", sampled_at="2026-01-01T00:00:00Z")
    assert MESIngestMeasurement(**mes, values=[1]).values == [1]
    with pytest.raises(ValidationError):
        MESIngestMeasurement(**mes, values=[1] * 4097)
    with pytest.raises(ValidationError):
        MESIngestMeasurement(**mes, values=[1], raw_data={"data": ["x" * 8192] * 8})


async def test_rejected_graph_and_connector_errors_do_not_echo_body():
    from fastapi.exceptions import RequestValidationError
    from starlette.requests import Request

    from app.core.import_body_limit import bounded_validation_error

    error = {"type": "value_error", "msg": "invalid", "loc": ("body",), "input": "private-data"}
    for path in ("/api/erp/ingest", "/api/mes/ingest", "/api/fmea/doc"):
        response = await bounded_validation_error(
            Request({"type": "http", "path": path, "headers": []}), RequestValidationError([error] * 30),
        )
        assert response.status_code == 422 and b"private-data" not in response.body
        assert len(json.loads(response.body)["detail"]) == 16


async def test_complete_middleware_stack_rejects_streamed_body(monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from app.config import settings
    from app.main import app

    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    monkeypatch.setattr("app.core.import_body_limit.MAX_API_BYTES", 8)

    async def chunks():
        yield b'{"user":'
        yield b'"abc"}'

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/auth/login", content=chunks(), headers={"Content-Type": "application/json"})
    assert response.status_code == 413
    assert response.json() == {"detail": "REQUEST_BODY_LIMIT"}
