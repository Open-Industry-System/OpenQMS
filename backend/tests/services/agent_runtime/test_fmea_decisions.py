"""The decision ledger cannot change either controlled document."""
import asyncio
import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.models.agent_pfmea_impact import FmeaImpactDecision
from app.models.agent_task import AgentTask
from app.models.audit import AuditLog
from app.models.fmea import FMEADocument
from app.services.agent import pi_agent
from app.services.fmea_impact_routing import classify
from app.services.version_service import _create_fmea_version_no_commit
from tests.e2e import r7_automatic as automatic
from tests.e2e.test_r7_pfmea_impact_process import (  # noqa: F401
    d4_text_local_trial,
    owned_local_trial,
    r5_case,
    r6_delivery,
)


@pytest.mark.parametrize("text,expected", [
    ("装配工序发现支架结构刚度不足", {"DFMEA": (0,)}),
    ("功能设计容差与制造工艺不匹配", {"DFMEA": (0,), "PFMEA": (0,)}),
    ("规格公差偏大；换型程序误选；异常原因待确认", {"DFMEA": (0,), "PFMEA": (1,), "unknown": (2,)}),
    ("装配工序发现异响", {"unknown": (0,)}),
    ("耐久试验后松动", {"unknown": (0,)}),
    ("装配工序发现，按规定扭矩装配仍能复现，连接面刚度不足", {"DFMEA": (0,)}),
    ("设计无异常，设备夹具定位错误", {"PFMEA": (0,)}),
    ("设备夹具定位错误；非设计问题", {"PFMEA": (0,), "unknown": (1,)}),
])
def test_only_verified_causal_statements_determine_scope(text, expected):
    assert classify(text) == expected


@pytest.mark.ci_r5_native
@pytest.mark.requires_db
@pytest.mark.asyncio
@pytest.mark.parametrize("r6_delivery", [automatic.case(automatic.DESIGN)], indirect=True, ids=["design"])
@pytest.mark.parametrize("relink", [False, True])
async def test_review_serializes_choices_and_binds_confirmation_to_new_approval(r6_delivery, monkeypatch, tmp_path, relink):  # noqa: F811
    c = r6_delivery
    await automatic.prepare(c, monkeypatch, tmp_path)
    await automatic.adopt(c, automatic.DESIGN)
    with monkeypatch.context() as unavailable:
        unavailable.setattr(pi_agent, "ROOT", tmp_path)
        await automatic.scan(c)
    failed, = (await automatic.overview(c))["items"]
    assert failed["status"] == "failed" and not failed["canDecide"] and not c.witness.a.actions
    await automatic.scan(c)
    item, = (await automatic.overview(c))["items"]
    assert item["canDecide"] and not item["canResolve"]
    url = f"/api/capa/{c.report_id}/pfmea-impact/decisions"

    async def save(choice, count, **extra):
        return await c.client.post(url, json=dict(taskId=item["taskId"], resultId=item["resultId"],
            choice=choice, expectedCount=count, reason="复核振动耐久记录", **extra))

    # Hold the same shared task lock as a report poll throughout both writes.
    async with c.session() as reader:
        await reader.scalar(select(AgentTask.task_id).where(
            AgentTask.task_id == UUID(item["taskId"])).with_for_update(read=True))
        results = await asyncio.gather(save("verify", 0), save("verify", 0))
    assert sorted(result.status_code for result in results) == [200, 409]
    assert (await save("update", 1)).status_code == 200
    assert (await save("skip", 2)).status_code == 409
    assert (await save("resolved", 2, latestVersionId=item["latestVersionId"])).status_code == 409
    async with c.session() as db:
        doc = await db.get(FMEADocument, c.targets["DFMEA"])
        assert doc.status == "approved"
        approved = await _create_fmea_version_no_commit(db, doc, "approve", "振动耐久验证", c.admin_user_id)
        await db.commit()
    prior, = (await automatic.overview(c))["items"]
    assert prior["status"] == "stale" and not prior["canDecide"] and prior["canResolve"]
    assert prior["revision"] == "approved" and prior["latestVersionId"] == str(approved.version_id)
    assert (await save("resolved", 2, latestVersionId=str(uuid4()))).status_code == 409
    if relink:
        for confirm in (False, True):
            candidate, = [row for row in (await automatic.overview(c))["candidates"] if row["type"] == "DFMEA"]
            assert (await automatic.map_file(c, candidate, confirm=confirm)).status_code == 200
            history, = (await automatic.overview(c))["items"]
            assert not history["canResolve"] and not history["canDecide"]
            assert (await save("resolved", 2, latestVersionId=prior["latestVersionId"])).status_code == 409
        return
    assert (await save("resolved", 2, latestVersionId=prior["latestVersionId"])).status_code == 200
    final, = (await automatic.overview(c))["items"]
    assert not final["canResolve"]
    assert [d["choice"] for d in final["decisions"]] == ["verify", "update", "resolved"]
    async with c.session() as db:
        rows = (await db.scalars(select(FmeaImpactDecision).order_by(FmeaImpactDecision.sequence))).all()
        assert rows[2].reviewed_version_id == approved.version_id != rows[0].reviewed_version_id
        assert len((await db.scalars(select(AuditLog).where(AuditLog.action == "FMEA_IMPACT_DECISION"))).all()) == 3
        with pytest.raises(IntegrityError):
            await db.execute(update(FmeaImpactDecision).values(reason="replace"))


@pytest.mark.ci_r5_native
@pytest.mark.requires_db
@pytest.mark.asyncio
@pytest.mark.parametrize("r6_delivery", [automatic.case(automatic.MIXED)], indirect=True, ids=["mixed"])
async def test_background_worker_publishes_partial_results_without_page_reads(r6_delivery, monkeypatch, tmp_path):  # noqa: F811
    from app.services.agent import provider_adapter
    from app.services.fmea_impact_worker import worker
    from tests.e2e import test_r7_pfmea_impact_process as runtime

    c = r6_delivery
    await automatic.prepare(c, monkeypatch, tmp_path)

    def partial(context):
        if context["approved_target"]["fmea_type"] == "PFMEA":
            # A stuck model keeps asking for the confirmed page, even after feedback.
            scope_ref = context["pfmea_readings"][1]["scope_ref"]
            return {"kind": "page", "scope_ref": scope_ref, "cursor": None}
        return automatic._recommend(context)

    # Rendezvous at the model boundary. The design file must publish while
    # the other Pi run remains in flight, even if a second worker scans.
    both = asyncio.Event()
    resume = asyncio.Event()
    started = set()
    original = provider_adapter.chat_with_tools

    async def observe(pc, messages, tools):
        kind = json.loads(messages[-1]["content"])["approved_target"]["fmea_type"]
        started.add(kind)
        if started == {"PFMEA", "DFMEA"}:
            both.set()
        await both.wait()
        if kind == "PFMEA":
            await resume.wait()
        return await original(pc, messages, tools)

    monkeypatch.setattr(provider_adapter, "chat_with_tools", observe)
    monkeypatch.setattr(runtime, "_recommend", partial)
    loop = asyncio.create_task(worker(c.app.state))
    try:
        await automatic.adopt(c, automatic.MIXED)
        # Only observe durable tasks. No report, task creation or launch endpoint is called.
        async with asyncio.timeout(180):
            await both.wait()
            await automatic.scan(c)
            while True:
                async with c.session() as db:
                    statuses = (await db.scalars(select(AgentTask.status).where(
                        AgentTask.target_capa_id == c.report_id, AgentTask.request_key.startswith("auto-v1:"),
                    ))).all()
                if sorted(statuses) == ["completed", "ready"]:
                    resume.set()
                if sorted(statuses) == ["completed", "failed"]:
                    break
                await asyncio.sleep(1)
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
    assert resume.is_set()
    page = await automatic.overview(c)
    assert {row["type"]: (row["status"], row["canDecide"]) for row in page["items"]} == {
        "DFMEA": ("completed", True), "PFMEA": ("failed", False),
    }
    await automatic.scan(c)
    assert not c.witness.a.failures
    assert c.witness.a.actions == ["complete", "page", "page"]
    _, first, repeated = c.witness.a.bodies
    assert first == repeated and first["remaining_query_budget"]["calls"] == 14
    assert len(first["complete_coverage"]) == 1


@pytest.mark.ci_r5_native
@pytest.mark.requires_db
@pytest.mark.asyncio
@pytest.mark.parametrize("r6_delivery", [automatic.case(automatic.PROCESS)], indirect=True, ids=["process"])
async def test_automatic_search_miss_is_visible_and_cannot_spend_budget_twice(r6_delivery, monkeypatch, tmp_path):  # noqa: F811
    from app.models.agent_pfmea_impact import AgentPfmeaImpactReceipt
    from tests.e2e import test_r7_pfmea_impact_process as runtime

    c = r6_delivery
    await automatic.prepare(c, monkeypatch, tmp_path)
    requests = iter(["missing", " MISSING "])

    def repeat(context):
        term = next(requests, None)
        if term:
            return {"kind": "search", "term": term, "cursor": None}
        return automatic._recommend(context)

    monkeypatch.setattr(runtime, "_recommend", repeat)
    await automatic.adopt(c, automatic.PROCESS)
    await automatic.scan(c)
    assert not c.witness.a.failures
    assert c.witness.a.actions == ["search", "search", "complete"]
    first, missed, repeated = c.witness.a.bodies
    assert first["remaining_query_budget"]["calls"] == 14
    assert missed["remaining_query_budget"]["calls"] == 13
    assert missed["pfmea_readings"][-1]["term"] == "missing"
    assert missed["pfmea_readings"][-1]["candidates"] == []
    assert repeated == missed
    item, = (await automatic.overview(c))["items"]
    assert item["canDecide"]
    async with c.session() as db:
        releases = await db.scalars(select(AgentPfmeaImpactReceipt).where(AgentPfmeaImpactReceipt.kind == "release"))
        assert all("missing" not in str(row.payload).lower() for row in releases)


@pytest.mark.ci_r5_native
@pytest.mark.requires_db
@pytest.mark.asyncio
@pytest.mark.parametrize("r6_delivery", [automatic.case(automatic.MIXED)], indirect=True, ids=["links"])
async def test_employee_mapping_cannot_grant_or_redirect_model_access(r6_delivery, monkeypatch, tmp_path):  # noqa: F811
    from dataclasses import replace

    from app.models.agent_pfmea_impact import FmeaImpactMapping
    from app.models.agent_plugin import AgentPluginGrant
    from app.models.role import RolePermission
    from app.models.supplier import SupplierPPAPSubmission

    c = r6_delivery
    await automatic.prepare(c, monkeypatch, tmp_path, confirm=False)
    await automatic.adopt(c, automatic.MIXED)
    await automatic.scan(c)
    assert not c.witness.a.actions
    pilot = c.app.state.r7_impact_pilot
    report, = pilot.automation.reports
    limited = report.model_copy(update={"fmea_ids": (c.targets["DFMEA"],)})
    c.app.state.r7_impact_pilot = replace(pilot, automation=pilot.automation.model_copy(update={"reports": (limited,)}))
    choices = {row["type"]: row for row in (await automatic.overview(c))["candidates"]}
    design, process = choices["DFMEA"], choices["PFMEA"]
    assert design["enrolled"] and not process["enrolled"]
    assert (await automatic.map_file(c, {**process, "fmeaId": design["fmeaId"]})).status_code == 409
    assert (await automatic.map_file(c, process)).status_code == 200
    assert (await automatic.map_file(c, process)).status_code == 409
    await automatic.scan(c)
    assert not c.witness.a.actions

    async def permission(module, level):
        async with c.session() as db:
            await db.execute(update(RolePermission).where(RolePermission.role_id == c.role_id,
                RolePermission.module == module).values(permission_level=level))
            await db.commit()

    await permission("capa", 1)
    assert not any(row["canChange"] for row in (await automatic.overview(c))["candidates"])
    assert (await automatic.map_file(c, design)).status_code == 404
    await permission("capa", 3)
    await permission("ppap", 0)
    assert (await automatic.overview(c))["candidates"] == []
    assert (await automatic.map_file(c, design)).status_code == 404
    c.app.state.r7_impact_pilot = pilot
    await automatic.scan(c)
    assert not c.witness.a.actions
    await permission("ppap", 3)

    process, = [row for row in (await automatic.overview(c))["candidates"] if row["confirmed"]]
    assert (await automatic.map_file(c, process, confirm=False)).status_code == 200
    await automatic.scan(c)
    assert not c.witness.a.actions
    assert (await automatic.map_file(c, design)).status_code == 200
    async with c.session() as db:
        rows = (await db.scalars(select(FmeaImpactMapping).where(
            FmeaImpactMapping.fmea_id == c.targets["PFMEA"]).order_by(FmeaImpactMapping.sequence))).all()
        assert [r.confirmed for r in rows] == [True, False]
        await db.execute(update(AgentPluginGrant).where(
            AgentPluginGrant.installation_id == pilot.installation_id,
            AgentPluginGrant.object_ids.contains([str(c.targets["DFMEA"])]),
        ).values(enabled=False))
        await db.commit()
    await automatic.scan(c)
    assert not c.witness.a.actions
    async with c.session() as db:
        await db.execute(update(SupplierPPAPSubmission).where(
            SupplierPPAPSubmission.submission_id == c.submission_id).values(drawing_revision="C"))
        await db.commit()
    assert (await automatic.overview(c))["candidates"] == []
    assert not c.witness.a.bodies
