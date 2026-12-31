from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest


def test_only_original_signed_epoch_can_replay_a_completed_run():
    from app.services.agent_runtime.pfmea_impact_runtime import validate_run_lifecycle

    before = datetime.now(UTC)
    task = SimpleNamespace(status="ready")
    run = SimpleNamespace(status="active", lease_epoch=3, lease_expires_at=before + timedelta(minutes=1),
                          claim_key="issued")
    assert validate_run_lifecycle(task, run, 3, terminal_replay=False) is False
    with pytest.raises(PermissionError):
        validate_run_lifecycle(task, run, 2, terminal_replay=True)
    task.status, run.status, run.lease_epoch, run.lease_expires_at, run.claim_key = (
        "completed", "completed", 4, None, None,
    )
    assert validate_run_lifecycle(task, run, 3, terminal_replay=True) is True
    for epoch, replay in ((3, False), (4, True), (2, True)):
        with pytest.raises(PermissionError):
            validate_run_lifecycle(task, run, epoch, terminal_replay=replay)


def test_scope_handles_bind_exact_run_lease_snapshot_and_selected_step():
    from dataclasses import replace

    from app.services.agent_runtime.pfmea_impact_projections import read_step_handle, step_handle
    from app.services.agent_runtime.pfmea_impact_release import PageScope

    scope = PageScope(uuid4(), uuid4(), 1, "binding", "snapshot", "directory")
    handle = step_handle(scope, "工序.1")
    assert read_step_handle(scope, handle) == "工序.1"
    for other in (replace(scope, run_id=uuid4()), replace(scope, lease_epoch=2),
                  replace(scope, snapshot_digest="another")):
        with pytest.raises(PermissionError):
            read_step_handle(other, handle)
    with pytest.raises(PermissionError):
        read_step_handle(scope, handle[:-1])


def test_release_envelope_binds_bytes_and_original_epoch():
    import base64
    from hashlib import sha256

    from app.services.agent_runtime.pfmea_impact_projections import release_envelope
    from app.services.agent_runtime.pfmea_impact_release import PageScope

    scope = PageScope(uuid4(), uuid4(), 1, "binding", "snapshot", "opaque-scope")
    receipt = uuid4()
    body = b'{"elements":[]}'
    result = release_envelope(scope, receipt, body, page_key="a" * 64, cursor="next")
    assert base64.b64decode(result["projection_bytes"]) == body
    assert result["payload_digest"] == sha256(body).hexdigest()
    assert result["lease_epoch"] == 1 and result["receipt_id"] == str(receipt)
    assert result["scope_ref"] == "opaque-scope" and result["next_cursor"] == "next"


def test_model_turn_parses_only_fixed_operations_without_endpoint_or_write_injection():
    import json

    from pydantic import ValidationError

    from app.services.agent_runtime.pfmea_impact_inference import parse_action

    planned = {"kind": "search", "term": "OP-30", "cursor": None}
    assert parse_action(json.dumps(planned)) == planned
    for payload in (
        {"kind": "write", "node_id": "op30"},
        {**planned, "endpoint": "http://127.0.0.1/other"},
        {"kind": "page", "scope_ref": "a", "cursor": ""},
        {"kind": "complete", "analyses": [], "assessments": []},
    ):
        with pytest.raises(ValidationError):
            parse_action(json.dumps(payload))


@pytest.mark.asyncio
async def test_disabled_r7_routes_are_hidden_before_tenant_and_auth(monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from app.config import settings
    from app.main import app

    monkeypatch.setattr(settings, "AGENT_TASK_RUNTIME_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_R7_PFMEA_IMPACT_ENABLED", False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for path in ("/api/agent/runtime/pfmea-impact/material",
                     "/api/capa/not-a-uuid/pfmea-impact/targets"):
            response = await client.get(path)
            assert response.status_code == 404
            assert response.json()["detail"]


def test_model_reads_exact_confirmed_page_even_when_accounting_keys_are_sorted_differently(monkeypatch):
    from hashlib import sha256

    from app.services.agent_runtime import pfmea_impact_inference as service
    from app.services.fmea_impact_projection import ImpactElement, ImpactPage

    page = ImpactPage("a" * 64, (
        ImpactElement("ProcessStep", node_id="step", name="OP30"),
        ImpactElement("HAS_FAILURE_MODE", source_id="step", target_id="failure"),
    ))
    released = SimpleNamespace(
        page_key=page.key,
        payload={"scope_ref": "scope", "element_keys": sorted(item.accounting_key for item in page.elements),
                 "payload_digest": sha256(page.projection_bytes()).hexdigest()},
    )
    monkeypatch.setattr(service, "_step_plan", lambda current, scope: (page,))
    assert service._page_context(None, released)["elements"][0]["name"] == "OP30"
    released.payload["payload_digest"] = "b" * 64
    with pytest.raises(PermissionError):
        service._page_context(None, released)


def test_automatic_read_history_keeps_signed_continuations_and_new_runs_separate():
    from app.services.agent_runtime.pfmea_impact_inference import ReadHistory

    history = ReadHistory()
    first = dict(kind="search", term="OP40", cursor=None)
    assert history.accept(first)
    assert not history.accept(dict(first, term=" op40 "))
    assert history.accept(dict(first, cursor="continuation"))
    page = dict(kind="page", scope_ref="approved", cursor=None)
    assert history.accept(page)
    assert not history.accept(page)
    assert history.accept(dict(page, cursor="page-2"))
    assert history.accept(dict(page, scope_ref="another"))
    assert ReadHistory().accept(first)


@pytest.mark.requires_db
@pytest.mark.asyncio
async def test_mixed_report_serial_fallback_and_cancellation_join_both_files(db, monkeypatch):
    import asyncio

    from app.services import fmea_impact_worker as worker
    from app.services.agent.assistant_capacity import AssistantBusy, inference_slot

    actor = SimpleNamespace(user=SimpleNamespace(user_id=uuid4()))
    tenant = SimpleNamespace(schema_name="public")
    pending = {"DFMEA": ["design", "next-design"], "PFMEA": ["process"]}
    started = []
    finished = []
    stopping = asyncio.Event()
    both = asyncio.Event()
    serial = True

    async def assess(engine, binding, scope, state, task_id):
        started.append(task_id)
        if serial:
            await asyncio.sleep(0)
            assert len(started) == len(finished) + 1
        else:
            if len(started) == 2:
                both.set()
            try:
                await asyncio.Event().wait()
            finally:
                finished.append(task_id)
                await stopping.wait()
            return
        finished.append(task_id)

    monkeypatch.setattr(worker, "_run_file", assess)
    async with inference_slot(db.bind, tenant.schema_name, uuid4()):
        await worker._dispatch(db.bind, tenant, actor, None, pending)
    assert finished == ["design", "process", "next-design"]

    started.clear()
    finished.clear()
    serial = False
    batch = asyncio.create_task(worker._dispatch(db.bind, tenant, actor, None, pending))
    try:
        async with asyncio.timeout(5):
            await both.wait()
            batch.cancel()
            while len(finished) < 2:
                await asyncio.sleep(0.01)
            with pytest.raises(AssistantBusy):
                async with inference_slot(db.bind, tenant.schema_name, uuid4()):
                    pytest.fail("capacity released before child cleanup")
    finally:
        stopping.set()
        if not batch.cancelling():
            batch.cancel()
        await asyncio.gather(batch, return_exceptions=True)
    assert batch.cancelled() and set(finished) == {"design", "process"}
    async with (
        inference_slot(db.bind, tenant.schema_name, actor.user.user_id),
        inference_slot(db.bind, tenant.schema_name, uuid4()),
    ):
        pass
