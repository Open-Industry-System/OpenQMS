"""AG-13–16 private preparation via employee HTTP, real Pi and a synthetic relay."""
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update

from app.config import settings
from app.models.agent_plugin import AgentPluginGrant
from app.models.agent_task import AgentInvestigationDraft, AgentTaskGrant
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.services.agent import pi_agent, provider_adapter
from tests.quality_agent_gates.test_draft_contract import (
    RUNTIME_URL, TASK_URL, _capa_snapshot, _result_request,
    committed_runtime, context_delivery, delivery, direct_caps, draft_case, ready_owned,  # noqa: F401
)

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]


async def _prepare(case, mode="manual", *, gap=True):
    payload = await _result_request(case)
    if not gap:
        payload["payload"]["missing_information"] = []
    result = await case.runtime.post(RUNTIME_URL + "/results", json=payload)
    assert result.status_code == 200, result.text
    base = f"{TASK_URL}/{case.task_id}"
    await _mode(case, mode)
    return base + "/investigation-drafts", dict(result_id=result.json()["result_id"],
        expected_mode=mode, idempotency_key=str(uuid4()))


async def _mode(case, mode):
    response = await case.owner.put(f"{TASK_URL}/{case.task_id}/approval-mode", json={"approval_mode": mode})
    assert response.status_code == 200, response.text


async def _request(case, url, body):
    response = await case.owner.post(url, json=body)
    assert response.status_code == 201, response.text
    return response.json()


async def test_ag14_15_16_one_task_mode_switch_and_employee_decisions(draft_case):
    case = draft_case
    before = await _capa_snapshot(case)
    url, body = await _prepare(case)
    assert (await case.engineer.post(url, json=body)).status_code in (403, 404)
    assert (await case.runtime.post(url, json=body)).status_code in (400, 401, 403)
    assert (await case.owner.post(url, json={**body, "status": "saved"})).status_code == 422
    old = await _request(case, url, body)
    assert old["status"] == "pending" and old["evidence"] and old["follow_up"]
    await _mode(case, "full")
    assert await _request(case, url, body) == old
    assert (await case.owner.post(url, json={**body, "expected_mode": "full"})).status_code == 409
    assert (await case.owner.post(url, json={**body, "idempotency_key": str(uuid4())})).status_code == 409
    direct = await _request(case, url, {**body, "expected_mode": "full", "idempotency_key": str(uuid4())})
    assert (direct["status"], direct["review"]) == ("saved", "direct")
    rows = (await case.owner.get(url)).json()["items"]
    assert rows == [direct, old]
    assert "SECRET" not in str(rows) and "conditional_recommendations" not in str(rows)
    await _mode(case, "manual")
    for decision, expected in (("save", "saved"), ("reject", "rejected"), ("cancel", "cancelled")):
        item = old if decision == "save" else await _request(case, url, {**body, "idempotency_key": str(uuid4())})
        endpoint = f"{url}/{item['draft_id']}/decision"
        assert item["status"] == "pending"
        assert (await case.other_engineer.post(endpoint, json={"decision": decision})).status_code in (403, 404)
        first = await case.owner.post(endpoint, json={"decision": decision})
        assert first.json()["status"] == expected
        assert (await case.owner.post(endpoint, json={"decision": decision})).json() == first.json()
        conflict = "cancel" if decision == "save" else "save"
        assert (await case.owner.post(endpoint, json={"decision": conflict})).status_code == 409
    assert await _capa_snapshot(case) == before
    async with case.session() as db:
        saved = (await db.scalars(select(AgentInvestigationDraft).where(
            AgentInvestigationDraft.material.is_not(None)))).all()
        assert len(saved) == 2
        audits = (await db.scalars(select(AuditLog).where(AuditLog.action == "AGENT_INVESTIGATION_SAVED"))).all()
        assert {a.record_id for a in audits} == {row.draft_id for row in saved}
        assert len(audits) == 2 and all(a.operated_by == case.owner_id for a in audits)
        assert all("来料" not in str(a.changed_fields) for a in audits)


def _relay(monkeypatch, infer):
    async def client(db):
        return provider_adapter.ProviderClient("openai", None, "review-test")

    monkeypatch.setattr(settings, "AI_RELAY_ONLY", True)
    monkeypatch.setattr(settings, "LLM_BASE_URL", "https://relay.invalid/v1")
    monkeypatch.setattr(settings, "LLM_MODEL", "review-test")
    monkeypatch.setattr(provider_adapter, "build_client", client)
    monkeypatch.setattr(provider_adapter, "chat_with_tools", infer)


async def test_ag13_real_pi_classifier_and_deeper_review(draft_case, monkeypatch, tmp_path):
    case = draft_case
    before = await _capa_snapshot(case)
    url, body = await _prepare(case, "auto", gap=False)
    calls = []
    replies = []

    async def infer(client, messages, tools):
        calls.append(messages)
        reply = replies.pop(0)
        if reply == "timeout":
            raise TimeoutError
        return provider_adapter.AssistantTurn(reply, [])

    _relay(monkeypatch, infer)
    for answers, expected, reason in (
        (['{"needs_review":false}'], "saved", "clear"),
        (['{"needs_review":true}', '{"decision":"allow"}'], "saved", "allow"),
        (['{"needs_review":true}', '{"decision":"deny"}'], "rejected", "deny"),
        (['{"needs_review":true}', '{"decision":"human"}'], "pending", "human"),
        (['{"needs_review":true}', 'timeout'], "pending", "unavailable"),
        (['{"needs_review":true}', '{"decision":"allow","extra":true}'], "pending", "unavailable"),
        (['{"needs_review":0}'], "pending", "unavailable"),
        (['{"needs_review":true,"needs_review":false}'], "pending", "unavailable"),
    ):
        calls.clear()
        replies.extend(answers)
        request = {**body, "idempotency_key": str(uuid4())}
        item = await _request(case, url, request)
        assert (item["status"], item["review"]) == (expected, reason)
        assert await _request(case, url, request) == item
        assert len(calls) == len(answers) and not replies
        assert "来料" not in str(calls) and str(case.report_id) not in str(calls)
        if expected == "rejected":
            assert (await case.owner.post(f"{url}/{item['draft_id']}/decision", json={"decision": "save"})).status_code == 409
    calls.clear()
    monkeypatch.setattr(pi_agent, "ROOT", tmp_path)
    assert (await _request(case, url, body))["status"] == "pending"
    assert not calls and await _capa_snapshot(case) == before


async def test_ag13_gaps_force_review_and_revocation_stops_pi(draft_case, monkeypatch):
    case = draft_case
    url, body = await _prepare(case, "auto")
    calls = []
    monkeypatch.setattr(settings, "AI_RELAY_ONLY", False)
    pending = await _request(case, url, body)
    assert pending["review"] == "unavailable" and pending["status"] == "pending"

    async def infer(client, messages, tools):
        calls.append(messages)
        if len(calls) == 1:
            return provider_adapter.AssistantTurn('{"needs_review":false}', [])
        async with case.session() as db:
            await db.execute(update(AgentPluginGrant).where(
                AgentPluginGrant.installation_id == case.plugin_id).values(enabled=False))
            await db.commit()
        return provider_adapter.AssistantTurn('{"decision":"allow"}', [])

    _relay(monkeypatch, infer)
    response = await case.owner.post(url, json={**body, "idempotency_key": str(uuid4())})
    assert response.status_code == 403 and len(calls) == 2
    assert (await case.owner.get(url)).status_code == 403
    assert (await case.owner.post(url, json=body)).status_code == 403
    assert len(calls) == 2
    async with case.session() as db:
        assert not await db.scalar(select(AgentInvestigationDraft).where(AgentInvestigationDraft.material.is_not(None)))


async def test_ag14_version_change_and_expired_task_grant(draft_case):
    case = draft_case
    url, body = await _prepare(case)
    item = await _request(case, url, body)
    async with case.session() as db:
        report = await db.get(CAPAEightD, case.report_id)
        report.document_no += "-edited"
        await db.commit()
    endpoint = f"{url}/{item['draft_id']}/decision"
    assert (await case.owner.post(endpoint, json={"decision": "save"})).status_code == 409
    assert (await case.owner.post(url, json=body)).status_code == 409
    async with case.session() as db:
        assert (await db.get(AgentInvestigationDraft, UUID(item["draft_id"]))).material is None
        await db.execute(update(AgentTaskGrant).where(AgentTaskGrant.task_id == case.task_id)
                         .values(expires_at=report.created_at))
        await db.commit()
    assert (await case.owner.get(url)).status_code == 403
