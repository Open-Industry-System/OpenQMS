"""Owned test tenant, real D4 proof, staff D5 adoption and a loopback model."""
import json
from datetime import UTC, datetime

from sqlalchemy import update

from app.api import capa_r6, pfmea_impact_tasks
from app.config import settings
from app.models.apqp import APQPProject
from app.models.capa import CAPAEightD
from app.models.supplier import Supplier, SupplierPPAPSubmission
from app.models.fmea import FMEADocument
from app.models.role import RolePermission
from app.models.user import User
from app.services.agent_runtime.pfmea_impact_pilot import load_impact_pilot
from app.services.version_service import _create_fmea_version_no_commit
from tests.fmea.test_fmea_impact_projection import _snapshot
from tests.services.agent_runtime.test_r5_model_binding import _managed_claim

DESIGN = "支架连接面设计刚度不足"
PROCESS = "换型后装配工序误选扭矩程序"
MIXED = DESIGN + "；" + PROCESS
MEASURES = {
    DESIGN: "增加支架加强筋并补充振动验证",
    PROCESS: "拧紧程序由工单自动匹配",
}
MEASURES[MIXED] = "，".join(MEASURES.values())


def case(root):
    return dict(root=root, evidence="对照复测已复现松动，验证记录与根因一致。", title="耐久试验后支架紧固件松动", document_no="8D-2026-0268",
                description="振动耐久试验后，支架连接处出现松动，残余扭矩低于规范下限。")


def _graph(kind):
    graph = _snapshot()
    names = {
        "step": "OP40 支架拧紧", "element": "拧紧控制器", "fn": "按工单选择程序",
        "mode": "扭矩不足", "effect": "支架松动", "cause-a": "程序选择错误",
        "cause-b": "换型后沿用上批参数", "control-a": "人工核对程序号", "control-b": "末件扭矩复测",
    }
    if kind == "DFMEA":
        names.update(step="支架", fn="保持连接预紧力", mode="预紧力衰减", **{
            "cause-a": "连接面刚度不足", "cause-b": "支架局部变形",
            "control-a": "静载刚度校核", "control-b": "装配后静态扭矩试验",
        })
        graph["nodes"] = [node for node in graph["nodes"] if node["id"] != "element"]
        graph["nodes"][0]["type"] = "Component"
        graph["nodes"][1]["type"] = "Function"
        graph["edges"][:2] = [{"source": "step", "target": "fn", "type": "HAS_FUNCTION"}]
    for node in graph["nodes"]:
        node["name"] = names[node["id"]]
        del node["private_note"]
    return graph


def _recommend(context):
    design = context["approved_target"]["fmea_type"] == "DFMEA"
    assert context["applicable_roots"] == [DESIGN if design else PROCESS]
    readings = context["pfmea_readings"]
    if not readings:
        return {"kind": "search", "term": "支架" if design else "OP40", "cursor": None}
    candidate, = readings[0]["candidates"]
    if len(readings) == 1:
        return {"kind": "page", "scope_ref": candidate["scope_ref"], "cursor": None}
    nodes = readings[1]["node_sources"]
    measure, = context["formal_capa"]["measures"]
    reason = "支架连接面仅做静载校核，缺少振动耐久验证。" if design else "OP40 依赖人工核对，换型时仍可能选错扭矩程序。"
    proposal = "增加振动耐久后的残余扭矩验证。" if design else "增加工单与扭矩程序匹配校验，不一致时禁止启动。"
    return {
        "kind": "complete",
        "analyses": [{
            "analysis_ref": "risk", "reason": reason, "fact_refs": measure["source_ids"][:1],
            "inference": "控制未覆盖已验证的复发条件。",
        }],
        "assessments": [{
            **measure["key"], "analysis_ref": "risk", "conclusion": "impact_found",
            "evidence_refs": list(dict.fromkeys([*measure["source_ids"], *nodes.values()])),
            "coverage_refs": [], "exclusion_refs": [], "missing_information": [],
            "node_adjustments": [{"target_ref": nodes["control-a"], "proposal": proposal}],
        }],
    }


async def prepare(c, monkeypatch, tmp_path, *, confirm=True):
    from tests.e2e import test_r7_pfmea_impact_process as runtime

    c.app.include_router(capa_r6.router)
    c.app.include_router(pfmea_impact_tasks.router)
    monkeypatch.setattr(settings, "AGENT_R7_PFMEA_IMPACT_ENABLED", True)
    advanced = await c.client.post(f"/api/capa/{c.report_id}/advance", json={})
    assert advanced.status_code == 200, advanced.text
    await _managed_claim(c)
    auth = {"Authorization": "Bearer " + c.token}
    model = await c.client.post("/api/agent/runtime/model/infer", json={}, headers=auth)
    assert model.status_code == 200, model.text
    saved = await c.client.post("/api/agent/runtime/capa/d5/proposals",
        json={"command_key": "auto-fixture", "text": "改善紧固件防松控制"}, headers=auth)
    assert saved.status_code == 200, saved.text
    c.proposal_id = saved.json()["proposal_id"]

    c.targets = {}
    async with c.session() as db:
        await db.execute(update(RolePermission).where(RolePermission.role_id == c.role_id,
            RolePermission.module.in_(("fmea", "planning", "ppap"))).values(permission_level=3))
        await db.execute(update(User).where(User.user_id == c.user_id).values(display_name="质量工程师"))
        for kind, number, title in (("DFMEA", "012", "支架连接结构"), ("PFMEA", "004", "支架总成装配")):
            doc = FMEADocument(
                document_no=f"{kind}-BRK-{number}", title=title, fmea_type=kind, status="approved",
                factory_id=c.factory_id, product_line_code=c.line, graph_data=_graph(kind),
                created_by=c.admin_user_id, approved_by=c.admin_user_id, approved_at=datetime.now(UTC),
            )
            db.add(doc)
            await db.flush()
            await _create_fmea_version_no_commit(db, doc, "approve", "初版批准", c.admin_user_id)
            c.targets[kind] = doc.fmea_id
        report = await db.get(CAPAEightD, c.report_id)
        report.gate_evidence = {"part_no": "BRK-12", "part_revision": "B", "lot_no": "BRK-LOT-23"}
        supplier = Supplier(factory_id=c.factory_id, created_by=c.admin_user_id, supplier_no="BRK-01", name="支架供应商", short_name="支架")
        db.add(supplier)
        await db.flush()
        submission = SupplierPPAPSubmission(factory_id=c.factory_id, product_line_code=c.line,
            supplier_id=supplier.supplier_id, ppap_no="PPAP-BRK-12", part_no="BRK-12", part_name="支架",
            drawing_revision="B", submission_level=3, status="approved", approved_by=c.admin_user_id,
            approved_at=datetime.now(UTC), created_by=c.admin_user_id)
        db.add(submission)
        await db.flush()
        project = APQPProject(factory_id=c.factory_id, created_by=c.admin_user_id, product_line_code=c.line,
            project_code="APQP-BRK-12", project_name="支架总成开发", product_name="支架总成",
            ppap_submission_id=submission.submission_id, dfmea_id=c.targets["DFMEA"], pfmea_id=c.targets["PFMEA"])
        db.add(project)
        await db.flush()
        c.project_id = project.project_id
        c.submission_id = submission.submission_id
        await db.commit()
    runtime._serve_model(c.witness.a)
    monkeypatch.setattr(runtime, "_recommend", _recommend)
    _, deployment = await runtime._enroll(c, tmp_path, c.targets["PFMEA"], monkeypatch,
        additional_targets=[c.targets["DFMEA"]])
    path = tmp_path / "r7-policy.json"
    policy = json.loads(path.read_text())
    policy["automation"] = {
        "actor_id": str(c.user_id), "deployment_id": deployment,
        "reports": [{"report_id": str(c.report_id), "fmea_ids": list(map(str, c.targets.values()))}],
    }
    path.write_text(json.dumps(policy))
    c.app.state.r7_impact_pilot = load_impact_pilot(str(path), enabled=True, runtime_enabled=True, tenant_mode="dev")
    assert c.app.state.r7_impact_pilot
    if confirm:
        links = (await overview(c))["candidates"]
        assert len(links) == 2
        for link in links:
            saved = await map_file(c, link)
            assert saved.status_code == 200, saved.text


async def map_file(c, link, *, confirm=True):
    return await c.client.post(f"/api/capa/{c.report_id}/pfmea-impact/mappings", json={
        "fmeaId": link["fmeaId"], "versionId": link["versionId"], "token": link["token"], "confirm": confirm,
    })


async def adopt(c, root):
    response = await c.client.post(f"/api/capa/{c.report_id}/d5-proposals/{c.proposal_id}/adopt",
        json={"operation_key": "employee-adoption", "final_text": MEASURES[root]})
    assert response.status_code == 200, response.text
    return response.json()["measure_id"]


async def scan(c):
    from app.services.fmea_impact_worker import reconcile

    async with c.session() as db:
        await reconcile(db, c.app.state)


async def overview(c):
    response = await c.client.get(f"/api/capa/{c.report_id}/pfmea-impact/overview")
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()
