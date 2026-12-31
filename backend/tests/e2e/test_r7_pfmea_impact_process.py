"""Actual Pi process, owned tenant, and deterministic loopback model."""

import asyncio
import json
import socket
import sys
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import uvicorn
from sqlalchemy import select, update

from app.api import pfmea_impact_tasks
from app.config import settings
from app.models.agent_pfmea_impact import AgentPfmeaImpactReceipt
from app.models.agent_runtime_event import AgentResult
from app.models.agent_task import AgentRun, AgentTask
from app.models.fmea import FMEADocument
from app.services.agent import pi_agent, provider_adapter
from app.services.agent_runtime import pfmea_impact_activation
from app.services.agent_runtime import pfmea_impact_projections as projection
from app.services.agent_runtime.pfmea_impact_pilot import load_impact_pilot
from app.services.agent_runtime.pfmea_impact_tasks import R7_PLUGIN_KEY, R7_PROFILE
from app.services.version_service import _create_fmea_version_no_commit
from tests.capa.test_capa_impact_material import (  # noqa: F401
    adopted_case,
    d4_text_local_trial,
    owned_local_trial,
    r5_case,
    r6_delivery,
)
from tests.e2e import r7_automatic as automatic
from tests.e2e.agent_local_trial_harness import business_snapshot
from tests.fmea.test_fmea_impact_projection import _snapshot

pytestmark = [pytest.mark.ci_r5_native, pytest.mark.requires_db, pytest.mark.asyncio]
_PRIVATE = "IN_REVIEW_DRAFT_MUST_NOT_ENTER_R7"
_R7_TEST_TOKEN = "synthetic-r7-fixture-only"
_ADJUSTMENT = "Add an independent torque recipe check at OP40."
_GAP = "No station applicability evidence for this measure."


def _recommend(context):
    """Locate live handles and references exactly as the approved model can."""
    readings = context["pfmea_readings"]
    if not readings:
        return {"kind": "search", "term": "OP40", "cursor": None}
    candidate, = readings[0]["candidates"]
    pages = [reading for reading in readings if "page" in reading]
    cursor = pages[-1]["next_cursor"] if pages else None
    if not pages or cursor is not None:
        return {"kind": "page", "scope_ref": candidate["scope_ref"], "cursor": cursor}
    assert len(pages) == 2
    assert len(context["complete_coverage"]) == 1
    nodes = {node: ref for page in pages for node, ref in page["node_sources"].items()}
    cap = context["formal_capa"]
    first, second = sorted(cap["measures"], key=lambda item: item["text"])
    def formal_reference(measure):
        primary = cap["primary_source_id"]
        return [primary if primary in measure["source_ids"] else measure["source_ids"][0]]

    node_evidence = [nodes[node] for node in ("step", "element", "fn", "mode", "cause-a", "control-a")]
    return {
        "kind": "complete",
        "analyses": [
            {
                "analysis_ref": "recipe",
                "reason": "The approved OP40 failure chain includes loading the wrong torque program.",
                "fact_refs": formal_reference(first),
                "inference": "An independent recipe check could reduce recurrence of low torque.",
            },
            {
                "analysis_ref": "station-unknown", "reason": "The second measure lacks a reliable station link.",
                "fact_refs": formal_reference(second), "inference": "Its impact cannot be assessed from the current record.",
            },
        ],
        "assessments": [
            {
                **first["key"], "analysis_ref": "recipe", "conclusion": "impact_found",
                "evidence_refs": list(dict.fromkeys(first["source_ids"] + node_evidence)),
                "coverage_refs": [], "exclusion_refs": [], "missing_information": [],
                "node_adjustments": [{"target_ref": nodes["control-a"], "proposal": _ADJUSTMENT}],
            },
            {
                **second["key"], "analysis_ref": "station-unknown", "conclusion": "insufficient_evidence",
                "evidence_refs": [], "coverage_refs": [], "exclusion_refs": [],
                "missing_information": [_GAP], "node_adjustments": [],
            },
        ],
    }


def _serve_model(server):
    server.bodies.clear()
    server.actions = []
    server.failures = []

    class ScriptedModel(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            try:
                assert self.headers.get("Authorization") == f"Bearer {_R7_TEST_TOKEN}"
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                assert _PRIVATE not in json.dumps(body)
                context = json.loads(next(msg["content"] for msg in body["messages"] if msg["role"] == "user"))
                self.server.bodies.append(context)
                action = _recommend(context)
                self.server.actions.append(action["kind"])
            except Exception as error:
                self.server.failures.append(repr(error))
                self.send_error(400)
                return
            message = {"role": "assistant", "content": json.dumps(action)}
            payload = json.dumps({
                "id": "r7-synthetic", "object": "chat.completion", "created": 1, "model": "synthetic",
                "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server.RequestHandlerClass = ScriptedModel


async def _seed_approved_target(c):
    graph = _snapshot()
    # The complete OP40 chain spans two canonical pages.
    for number in range(8):
        node_id = f"cause-extra-{number:02d}"
        graph["nodes"].append({"id": node_id, "type": "FailureCause", "name": f"Additional cause {number}"})
        graph["edges"].append({"source": node_id, "target": "mode", "type": "CAUSE_OF"})
    async with c.session() as db:
        doc = FMEADocument(
            document_no="PFMEA-R7-NATIVE", title="Final assembly PFMEA", fmea_type="PFMEA",
            factory_id=c.factory_id, product_line_code=c.line, status="in_review",
            graph_data=graph, created_by=c.admin_user_id,
        )
        db.add(doc)
        await db.flush()
        approved = await _create_fmea_version_no_commit(db, doc, "approve", "Synthetic approval", c.admin_user_id)
        draft = deepcopy(graph)
        draft["nodes"][0]["name"] = _PRIVATE
        doc.graph_data = draft
        submitted = await _create_fmea_version_no_commit(db, doc, "submit", "Synthetic draft", c.admin_user_id)
        await db.commit()
    return doc.fmea_id, approved.version_id, submitted.version_id


async def _enroll(c, tmp_path, fmea_id, monkeypatch, *, additional_targets=()):
    response = await c.admin.post("/api/admin/agent-plugins", json={
        "plugin_key": R7_PLUGIN_KEY, "plugin_version": "1",
        "manifest": {"protocol_versions": ["1"], "required_capabilities": list(pfmea_impact_activation.GRANT_MATRIX)},
    })
    assert response.status_code == 201, response.text
    installation_id = response.json()["plugin"]["installation_id"]
    expires = datetime.now(UTC) + timedelta(minutes=10)
    model_body = c.model_body | {
        "profile": R7_PROFILE, "name": "Synthetic R7 model", "version": "r7-native",
        "credential_ref": "r5-env:R5_MODEL_CREDENTIAL_R7_NATIVE",
    }
    recipient_fields = ("kind", "provider", "model", "api_protocol", "base_url", "allowed_addresses", "credential_ref")
    recipient = {field: model_body[field] for field in recipient_fields}
    policy = tmp_path / "r7-policy.json"
    with policy.open("x") as stream:
        policy.chmod(0o600)
        json.dump({
            "schema_version": 3, "profile": R7_PROFILE, "tenant_id": str(c.binding.tenant_id),
            "tenant_generation": c.binding.generation, "installation_id": installation_id,
            "credential_epoch": 0, "plugin_version": "1", "expires_at": expires.isoformat(),
            "model_recipients": [recipient],
        }, stream)
    pilot = load_impact_pilot(str(policy), enabled=True, runtime_enabled=True, tenant_mode="dev")
    assert pilot is not None
    approved_recipient, = pilot.model_recipients
    existing_resolver = c.app.state.r5_credential_resolver

    def resolve_recipient(entry):
        if entry == approved_recipient:
            return _R7_TEST_TOKEN
        return existing_resolver(entry)

    monkeypatch.setattr(c.app.state, "r5_credential_resolver", resolve_recipient)
    c.app.state.r7_impact_pilot = pilot
    response = await c.admin.patch(f"/api/admin/agent-plugins/{installation_id}", json={"enabled": True})
    assert response.status_code == 200, response.text
    for capability, owner in pfmea_impact_activation.GRANT_MATRIX.items():
        for target in (c.report_id,) if owner == "report" else (fmea_id, *additional_targets):
            granted = await c.admin.post(f"/api/admin/agent-plugins/{installation_id}/grants", json={
                "capability_id": capability, "enabled": True, "expires_at": expires.isoformat(),
                "object_ids": [str(target)],
                "factory_ids": [str(c.factory_id)], "product_line_codes": [c.line],
            })
            assert granted.status_code == 201, granted.text
    model = await c.admin.post("/api/agent/models", json=model_body)
    assert model.status_code == 201, model.text
    return installation_id, model.json()["deployment_id"]


@pytest_asyncio.fixture
async def native_impact(adopted_case, monkeypatch, tmp_path):  # noqa: F811 - pytest fixture injection
    c = adopted_case
    monkeypatch.setattr(settings, "AGENT_R7_PFMEA_IMPACT_ENABLED", True)
    c.app.include_router(pfmea_impact_tasks.router)
    assert not c.app.dependency_overrides
    fmea_id, approved_id, draft_id = await _seed_approved_target(c)
    _serve_model(c.witness.a)
    frames = []
    spawn = asyncio.create_subprocess_exec

    async def inspect_pi(*args, **kwargs):
        child = await spawn(*args, **kwargs)
        if not any(str(arg).endswith("/pi-agent/agent.mjs") for arg in args):
            return child
        assert kwargs["env"] == {}
        write = child.stdin.write

        def record(data):
            frames.append(json.loads(data))
            return write(data)

        child.stdin.write = record
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", inspect_pi)

    install_id, deploy_id = await _enroll(c, tmp_path, fmea_id, monkeypatch)
    async with _employee_http(c) as employee:
        request = {
            "installation_id": install_id, "model_deployment_id": deploy_id,
            "fmea_id": str(fmea_id), "approved_version_id": str(approved_id),
            "request_key": f"r7-native-{uuid4().hex}",
        }
        yield SimpleNamespace(owned=c, employee=employee, pi_frames=frames, request=request,
            base=f"/api/capa/{c.report_id}/pfmea-impact", draft_id=draft_id, fmea_id=fmea_id)


@asynccontextmanager
async def _employee_http(c):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(c.app, log_level="error", access_log=False,
            lifespan="off", proxy_headers=False))
        runner = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            for _ in range(300):
                if server.started:
                    break
                if runner.done():
                    await runner
                await asyncio.sleep(.01)
            assert server.started
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}",
                    headers=c.client.headers, timeout=130, trust_env=False) as employee:
                yield employee
        finally:
            server.should_exit = True
            await asyncio.wait_for(runner, 10)
            c.app.state.r7_impact_pilot = None


async def test_r7_pi_completes_paginated_assessment_and_preserves_business_state(native_impact):
    c = native_impact
    targets = await c.employee.get(c.base + "/targets")
    assert targets.status_code == 200, targets.text
    target, = [item for item in targets.json()["items"] if item["fmeaId"] == str(c.fmea_id)]
    assert target["approvedVersionId"] == c.request["approved_version_id"]
    assert target["approvedVersionLabel"] == "v1.0" and target["hasUnapprovedRevision"]
    options = await c.employee.get(c.base + "/options", params={
        "fmea_id": c.request["fmea_id"], "approved_version_id": c.request["approved_version_id"],
    })
    assert options.status_code == 200, options.text
    assert options.json()["items"] == [{
        "installation_id": c.request["installation_id"], "deployment_id": c.request["model_deployment_id"],
        "name": "Synthetic R7 model", "version": "r7-native", "kind": "local",
    }]
    before = await business_snapshot(c.owned)
    rejected = await c.employee.post(c.base + "/tasks", json=c.request | {"approved_version_id": str(c.draft_id)})
    assert rejected.status_code == 404, rejected.text
    created = await c.employee.post(c.base + "/tasks", json=c.request)
    assert created.status_code == 201, created.text
    task_id = created.json()["taskId"]
    url = c.base + "/tasks/" + task_id
    launched = await c.employee.post(url + "/launch")
    assert launched.status_code == 200, (launched.text, c.owned.witness.a.failures)
    assert launched.json()["status"] == "completed"
    expected_tools = ["read_material", "search", "page", "page", "complete"]
    assert [call["name"] for frame in c.pi_frames for call in frame.get("calls", [])] == expected_tools
    assert all(set(call) == {"id", "name"} for frame in c.pi_frames for call in frame.get("calls", []))
    pi_input = json.dumps(c.pi_frames)
    assert _ADJUSTMENT not in pi_input and "employee measure" not in pi_input
    assert _R7_TEST_TOKEN not in pi_input
    assert c.owned.witness.a.actions == ["search", "page", "page", "complete"]
    assert c.owned.witness.b.bodies == []
    assert c.owned.witness.a.failures == []

    result_id = launched.json()["resultId"]
    result_url = f"{url}/results/{result_id}"
    review = await c.employee.get(result_url)
    assert review.status_code == 200 and review.headers["cache-control"] == "no-store", review.text
    result = review.json()
    assert result["freshness"] == "current" and result["approvedVersionLabel"] == "v1.0"
    assert result["conclusion"] == "impact_found"
    assert {item["measureId"] for item in result["measures"]} == {str(i) for i in c.owned.impact_measure_ids}
    outcomes = {item["conclusion"]: item for item in result["measures"]}
    impact = outcomes["impact_found"]
    assert impact["adjustments"] == [_ADJUSTMENT]
    assert outcomes["insufficient_evidence"]["gaps"] == [_GAP]
    source, = [item["id"] for item in impact["evidence"] if item["label"] == "PFMEA v1.0 · control-a"]
    evidence = await c.employee.get(f"{result_url}/sources/{source}")
    assert evidence.status_code == 200 and evidence.json()["text"] == "Verify program"
    assert await business_snapshot(c.owned) == before

    async with c.owned.session() as db:
        receipts = (await db.scalars(select(AgentPfmeaImpactReceipt.kind).where(
            AgentPfmeaImpactReceipt.task_id == UUID(task_id),
        ))).all()
        assert sorted(receipts) == sorted(["release"] * 4 + ["page_confirmation"] * 2 + ["coverage"])
        saved = (await db.scalars(select(AgentResult.result_id).where(AgentResult.task_id == UUID(task_id)))).all()
        assert saved == [UUID(result_id)]
        doc = await db.get(FMEADocument, c.fmea_id)
        newer = await _create_fmea_version_no_commit(db, doc, "approve", "Next approval", c.owned.admin_user_id)
        assert (newer.major_no, newer.minor_no) == (2, 0)
        await db.commit()

    historical = await c.employee.get(result_url)
    assert historical.status_code == 200, historical.text
    assert historical.json() == result | {"freshness": "stale"}
    old = await c.employee.post(c.base + "/tasks", json=c.request | {"request_key": "old-approved-rejected"})
    assert old.status_code == 404, old.text
    refreshed = await c.employee.get(c.base + "/targets")
    assert any(item["fmeaId"] == str(c.fmea_id) and item["approvedVersionId"] == str(newer.version_id)
               and item["approvedVersionLabel"] == "v2.0" for item in refreshed.json()["items"])


async def _failed_run_without_result(c, task_id):
    async with c.owned.session() as db:
        task = await db.get(AgentTask, UUID(task_id))
        assert task.status == "failed"
        run = (await db.scalars(select(AgentRun).where(AgentRun.task_id == task.task_id))).one()
        assert run.status == "failed" and run.lease_expires_at is None
        assert await db.scalar(select(AgentResult.result_id).where(AgentResult.task_id == task.task_id)) is None
        receipt = AgentPfmeaImpactReceipt
        return (await db.execute(select(receipt.kind, receipt.page_key, receipt.payload).where(
            AgentPfmeaImpactReceipt.task_id == task.task_id,
        ))).all()


def _after_complete_inference(c, monkeypatch, operation):
    """Change authority while the final model call is still in flight."""
    chat_with_tools = provider_adapter.chat_with_tools

    async def change_authority(*args, **kwargs):
        response = await chat_with_tools(*args, **kwargs)
        if c.owned.witness.a.actions[-1:] == ["complete"]:
            await operation()
        return response

    monkeypatch.setattr(provider_adapter, "chat_with_tools", change_authority)


async def test_r7_pi_no_result_does_not_publish(native_impact, monkeypatch):
    c = native_impact
    monkeypatch.setattr(sys.modules[__name__], "_recommend", lambda _: {"kind": "fail"})
    before = await business_snapshot(c.owned)
    created = await c.employee.post(c.base + "/tasks", json=c.request)
    assert created.status_code == 201, created.text
    task_id = created.json()["taskId"]
    task_url = f"{c.base}/tasks/{task_id}"
    launched = await c.employee.post(task_url + "/launch")
    assert launched.status_code == 200, launched.text
    assert launched.json() == {"status": "no_result", "taskId": task_id, "resultId": None}
    assert (await c.employee.get(task_url)).json() == launched.json()
    assert c.owned.witness.a.actions == ["fail"]
    receipts = await _failed_run_without_result(c, task_id)
    assert [receipt.kind for receipt in receipts] == ["release"]
    assert await business_snapshot(c.owned) == before


async def test_r7_pi_unavailable_stops_before_inference(native_impact, monkeypatch, tmp_path):
    c = native_impact
    monkeypatch.setattr(pi_agent, "ROOT", tmp_path)
    created = await c.employee.post(c.base + "/tasks", json=c.request)
    assert created.status_code == 201, created.text
    task_id = created.json()["taskId"]
    response = await c.employee.post(f"{c.base}/tasks/{task_id}/launch")
    assert response.status_code == 404, response.text
    assert await _failed_run_without_result(c, task_id) == []
    assert c.owned.witness.a.bodies == [] and c.owned.witness.b.bodies == []
    assert not c.pi_frames


async def test_r7_pi_drops_late_result_when_one_inherited_source_loses_access(native_impact, monkeypatch):
    c = native_impact
    assert c.owned.fmea_id != c.fmea_id

    async def revoke_inherited_source():
        async with c.owned.session() as db:
            await db.execute(update(FMEADocument).where(FMEADocument.fmea_id == c.owned.fmea_id)
                .values(product_line_code="OUTSIDE-R7"))
            await db.commit()

    _after_complete_inference(c, monkeypatch, revoke_inherited_source)
    created = await c.employee.post(c.base + "/tasks", json=c.request)
    assert created.status_code == 201, created.text
    task_id = created.json()["taskId"]
    launched = await c.employee.post(f"{c.base}/tasks/{task_id}/launch")
    assert launched.status_code == 404 and launched.json() == {"detail": "Impact assessment unavailable"}
    assert c.owned.witness.a.actions == ["search", "page", "page", "complete"]
    assert await _failed_run_without_result(c, task_id)
    targets = await c.employee.get(c.base + "/targets")
    assert targets.status_code == 200
    assert any(item["fmeaId"] == str(c.fmea_id) for item in targets.json()["items"])


async def test_r7_pi_lost_confirmation_preserves_sources_without_coverage(native_impact, monkeypatch):
    c = native_impact
    async def interrupted_confirmation(*_args, **_kwargs):
        raise ConnectionError("test interruption before confirmation")

    monkeypatch.setattr(projection, "confirm_projection", interrupted_confirmation)
    before = await business_snapshot(c.owned)
    created = await c.employee.post(c.base + "/tasks", json=c.request)
    assert created.status_code == 201, created.text
    task_id = created.json()["taskId"]
    launched = await c.employee.post(f"{c.base}/tasks/{task_id}/launch")
    assert launched.status_code == 404 and launched.json() == {"detail": "Impact assessment unavailable"}
    assert c.owned.witness.a.actions == ["search", "page"]
    receipts = await _failed_run_without_result(c, task_id)
    assert [receipt.kind for receipt in receipts] == ["release"] * 3
    page, = [receipt for receipt in receipts if receipt.page_key is not None]
    assert any(source["node_id"] for source in page.payload["sources"])
    assert await business_snapshot(c.owned) == before


async def test_r7_native_installation_toggle_stops_old_run_and_keeps_completed_history(native_impact, monkeypatch):
    c = native_impact
    created = await c.employee.post(c.base + "/tasks", json=c.request)
    assert created.status_code == 201, created.text
    first_url = f"{c.base}/tasks/{created.json()['taskId']}"
    completed = await c.employee.post(first_url + "/launch")
    assert completed.status_code == 200, (completed.text, c.owned.witness.a.failures)
    result_id = completed.json()["resultId"]
    history_url = f"{first_url}/results/{result_id}"
    first_history = await c.employee.get(history_url)
    assert first_history.status_code == 200, first_history.text
    c.owned.witness.a.actions.clear()

    async def toggle_installation():
        async with httpx.AsyncClient(base_url=c.employee.base_url, headers=c.owned.admin.headers,
                timeout=15, trust_env=False) as admin:
            url = f"/api/admin/agent-plugins/{c.request['installation_id']}"
            disabled = await admin.patch(url, json={"enabled": False})
            assert disabled.status_code == 200, disabled.text
            while_disabled = await c.employee.get(history_url)
            assert while_disabled.status_code == 200 and while_disabled.json() == first_history.json()
            enabled = await admin.patch(url, json={"enabled": True})
            assert enabled.status_code == 200, enabled.text

    _after_complete_inference(c, monkeypatch, toggle_installation)
    second = await c.employee.post(c.base + "/tasks", json=c.request | {"request_key": "r7-after-completed"})
    assert second.status_code == 201, second.text
    task_id = UUID(second.json()["taskId"])
    second_url = f"{c.base}/tasks/{task_id}"
    late = await c.employee.post(second_url + "/launch")
    assert late.status_code == 404, late.text
    assert c.owned.witness.a.actions == ["search", "page", "page", "complete"]
    async with c.owned.session() as db:
        task = await db.get(AgentTask, task_id)
        run = (await db.scalars(select(AgentRun).where(AgentRun.task_id == task_id))).one()
        assert task.status == "cancelled"
        assert run.status == "stopped" and run.lease_epoch == 2 and run.lease_expires_at is None
        assert await db.scalar(select(AgentResult.result_id).where(AgentResult.task_id == task_id)) is None
    assert (await c.employee.get(history_url)).json() == first_history.json()


@pytest.mark.parametrize("phase, expected_page_count", (("before-commit", 0), ("after-commit", 1)))
async def test_r7_native_projection_interruption_keeps_conservative_receipts(
    native_impact, monkeypatch, phase, expected_page_count,
):
    c = native_impact
    if phase == "before-commit":
        original_release = projection.record_release

        async def interrupted_release(*args, **kwargs):
            receipt_id = await original_release(*args, **kwargs)
            if kwargs.get("page_key") is not None:
                raise ConnectionError("test interruption before projection commit")
            return receipt_id

        monkeypatch.setattr(projection, "record_release", interrupted_release)
    else:
        original_page = projection.page_projection

        async def interrupted_page(*args, **kwargs):
            await original_page(*args, **kwargs)
            raise ConnectionError("test interruption before sending a committed projection")

        monkeypatch.setattr(projection, "page_projection", interrupted_page)

    created = await c.employee.post(c.base + "/tasks", json=c.request)
    assert created.status_code == 201, created.text
    task_id = created.json()["taskId"]
    launched = await c.employee.post(f"{c.base}/tasks/{task_id}/launch")
    assert launched.status_code == 404
    assert "control-a" not in launched.text
    receipts = await _failed_run_without_result(c, task_id)
    pages = [receipt for receipt in receipts if receipt.page_key is not None]
    assert len(pages) == expected_page_count
    assert all(receipt.kind == "release" for receipt in receipts)
    assert all(any(source["node_id"] for source in page.payload["sources"]) for page in pages)


async def test_r7_native_same_page_retry_does_not_advance_coverage(native_impact, monkeypatch):
    c = native_impact
    choose = _recommend
    observed_retry = False

    def repeat_page(context):
        nonlocal observed_retry
        readings = context["pfmea_readings"]
        seen = {item["page"]["page_key"] for item in readings if "page" in item}
        if len(seen) == 1:
            assert not context["complete_coverage"]
            if not observed_retry:
                observed_retry = True
                candidate, = readings[0]["candidates"]
                return {"kind": "page", "scope_ref": candidate["scope_ref"], "cursor": None}
        return choose(context)

    monkeypatch.setattr(sys.modules[__name__], "_recommend", repeat_page)
    created = await c.employee.post(c.base + "/tasks", json=c.request)
    assert created.status_code == 201, created.text
    task_id = created.json()["taskId"]
    response = await c.employee.post(f"{c.base}/tasks/{task_id}/launch")
    assert response.status_code == 200, (response.text, c.owned.witness.a.failures)
    assert observed_retry
    assert c.owned.witness.a.actions.count("page") == 3
    async with c.owned.session() as db:
        receipt = AgentPfmeaImpactReceipt
        rows = (await db.execute(select(receipt.kind, receipt.page_key).where(
            receipt.task_id == UUID(task_id),
        ))).all()
    pages = [key for kind, key in rows if kind == "release" and key is not None]
    confirmed = [key for kind, key in rows if kind == "page_confirmation"]
    assert len(pages) == 3 and len(set(pages)) == 2
    assert len(confirmed) == 2 and set(confirmed) == set(pages)
    assert [kind for kind, _ in rows].count("coverage") == 1


@pytest.mark.parametrize("case", ("insufficient_evidence", "no_impact_found", "incomplete_chain"))
async def test_r7_native_incomplete_reads_cannot_prove_no_impact(native_impact, monkeypatch, case):
    c = native_impact
    conclusion = "no_impact_found" if case == "no_impact_found" else "insufficient_evidence"
    if case == "incomplete_chain":
        async with c.owned.session() as db:
            doc = await db.get(FMEADocument, c.fmea_id)
            graph = _snapshot()
            graph["edges"] = [edge for edge in graph["edges"] if edge["type"] != "CAUSE_OF"]
            doc.graph_data = graph
            version = await _create_fmea_version_no_commit(
                db, doc, "approve", "Approved graph with unresolved cause", c.owned.admin_user_id,
            )
            c.request["approved_version_id"] = str(version.version_id)
            await db.commit()

    def unmatched(context):
        if not context["pfmea_readings"]:
            return {"kind": "search", "term": "OP40" if case == "incomplete_chain" else "unknown work station",
                    "cursor": None}
        reading, = context["pfmea_readings"]
        assert reading["next_cursor"] is None and context["complete_coverage"] == []
        if case == "incomplete_chain":
            candidate, = reading["candidates"]
            if not context["query_gaps"]:
                return {"kind": "page", "scope_ref": candidate["scope_ref"], "cursor": None}
            assert context["query_gaps"] == ["scope_incomplete"]
        else:
            assert reading["candidates"] == []
        material = context["formal_capa"]
        assessments = [
            {**measure["key"], "analysis_ref": "station-unresolved", "conclusion": conclusion,
             "evidence_refs": [measure["source_ids"][0]], "coverage_refs": [], "exclusion_refs": [],
             "missing_information": ["Need the signed work-station coordinate."], "node_adjustments": []}
            for measure in material["measures"]
        ]
        return {
            "kind": "complete", "assessments": assessments,
            "analyses": [{"analysis_ref": "station-unresolved", "reason": "The relevant failure chain cannot be verified.",
                          "fact_refs": [], "inference": "The process relationship remains unverified."}],
        }

    monkeypatch.setattr(sys.modules[__name__], "_recommend", unmatched)
    created = await c.employee.post(c.base + "/tasks", json=c.request)
    assert created.status_code == 201, created.text
    task_id = created.json()["taskId"]
    task_url = f"{c.base}/tasks/{task_id}"
    response = await c.employee.post(task_url + "/launch")
    assert c.owned.witness.a.actions == (
        ["search", "page", "complete"] if case == "incomplete_chain" else ["search", "complete"]
    )
    assert response.status_code == 200, (response.text, c.owned.witness.a.failures)
    saved = await c.employee.get(f"{task_url}/results/{response.json()['resultId']}")
    assert saved.status_code == 200, saved.text
    payload = saved.json()
    assert payload["conclusion"] == "insufficient_evidence"
    assert len(payload["measures"]) == 2
    if conclusion == "no_impact_found":
        assert all("正式排除依据" in measure["gaps"][0] for measure in payload["measures"])
    assert all(not measure["adjustments"] for measure in payload["measures"])


@pytest.mark.parametrize("r6_delivery,root,kind", [
    pytest.param(automatic.case(automatic.DESIGN), automatic.DESIGN, "DFMEA", id="design"),
    pytest.param(automatic.case(automatic.PROCESS), automatic.PROCESS, "PFMEA", id="process"),
], indirect=["r6_delivery"])
async def test_auto_impact_routes_only_verified_root_and_reassesses_new_approval(
    r6_delivery, root, kind, monkeypatch, tmp_path,  # noqa: F811
):
    c = r6_delivery
    await automatic.prepare(c, monkeypatch, tmp_path)
    await automatic.scan(c)
    assert not c.witness.a.actions
    await automatic.adopt(c, root)
    await automatic.scan(c)
    assert not c.witness.a.failures, c.witness.a.failures
    assert c.witness.a.actions == ["complete"]
    context, = c.witness.a.bodies
    lookup, page = context["pfmea_readings"]
    assert lookup["term"] == ("支架" if kind == "DFMEA" else "拧紧")
    assert lookup["candidates"][0]["scope_ref"] == page["scope_ref"]
    assert page["node_sources"]["control-a"]
    assert context["remaining_query_budget"]["calls"] == 14
    assert len(context["complete_coverage"]) == 1
    first = await automatic.overview(c)
    assert [(i["type"], i["status"]) for i in first["items"]] == [(kind, "completed")], first
    original = first["items"][0]
    assert original["approvedVersionLabel"] == "v1.0"
    assert original["review"]["conclusion"] == "impact_found"
    await automatic.scan(c)
    assert await automatic.overview(c) == first
    url = f"/api/capa/{c.report_id}/pfmea-impact/decisions"
    decision = dict(taskId=original["taskId"], resultId=original["resultId"], choice="skip",
                    expectedCount=0, reason="   ")
    assert (await c.client.post(url, json=decision)).status_code in (409, 422)
    decision["reason"] = "复核同批振动试验，沿用现行控制。"
    saved = await c.client.post(url, json=decision)
    assert saved.status_code == 200 and saved.json()["saved"], saved.text
    assert (await c.client.post(url, json=decision)).status_code == 409
    assert c.witness.a.actions == ["complete"]
    async with c.session() as db:
        doc = await db.get(FMEADocument, c.targets[kind])
        await _create_fmea_version_no_commit(db, doc, "approve", "换版核对", c.admin_user_id)
        await db.commit()
    await automatic.scan(c)
    items = (await automatic.overview(c))["items"]
    assert len(items) == 2
    prior, = [row for row in items if row["taskId"] == original["taskId"]]
    assert prior["status"] == "stale" and prior["resultId"] == original["resultId"]
    assert prior["decisions"][0]["reason"] == decision["reason"]
    assert not prior["canDecide"]
    current, = [row for row in items if row["status"] == "completed"]
    assert current["canDecide"] and current["decisions"] == []
    assert current["approvedVersionLabel"] == "v2.0" and current["resultId"] != prior["resultId"]
    assert c.witness.a.actions == ["complete"] * 2

    if kind == "PFMEA":
        measure = current["review"]["measures"][0]
        path = f"/api/capa/{c.report_id}/d5-measures/{measure['measureId']}"
        existing = await c.client.get(path)
        assert existing.status_code == 200, existing.text
        revised = "工单自动匹配扭矩程序，不一致时禁止启动"
        change = await c.client.post(path + "/corrections", json={
            "operation_key": "correct-program-interlock",
            "expected_measure_version": existing.json()["current_version"],
            "expected_material_version": existing.json()["material_version"],
            "final_text": revised, "reason": "补充不匹配时的阻断条件",
        })
        assert change.status_code == 200, change.text
        assert all(row["status"] == "stale" for row in (await automatic.overview(c))["items"])
        await automatic.scan(c)
        latest = (await automatic.overview(c))["items"]
        assert len(latest) == 3
        fresh, = [row for row in latest if row["status"] == "completed"]
        assert fresh["review"]["measures"][0]["text"] == revised
        assert fresh["approvedVersionLabel"] == "v2.0"
        assert all(row["review"]["measures"][0]["text"] == automatic.MEASURES[root]
                   for row in latest if row["status"] == "stale")
        # The correction no longer names the step. Pi asks the model for a search term.
        assert c.witness.a.actions == ["complete", "complete", "search", "complete"]
        assert not c.witness.a.bodies[-2]["pfmea_readings"]
        assert c.witness.a.bodies[-1]["pfmea_readings"][0]["term"] == "OP40"
