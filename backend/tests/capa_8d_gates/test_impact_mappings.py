"""Real report/product/document links. No model or runtime credentials are required."""
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.models.agent_pfmea_impact import FmeaImpactMapping
from app.models.apqp import APQPProject
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.control_plan import ControlPlan
from app.models.fmea import FMEADocument
from app.models.role import RolePermission
from app.services import fmea_impact_mapping as mapping
from app.services.version_service import _create_fmea_version_no_commit, stage_cp_version
from tests.conftest import _scope_for


@pytest.mark.requires_db
@pytest.mark.asyncio
async def test_report_part_revision_and_released_files_are_required_for_implicit_links(db, default_factory, admin_user):
    actor = admin_user.user_id
    scope = _scope_for(admin_user, default_factory)
    coordinates = dict(factory_id=default_factory.id, product_line_code="DC-DC-100")
    report = CAPAEightD(**coordinates, document_no="8D-MAP", title="泄漏", status="D5_CORRECTION",
        gate_evidence={"d2_fact_history": [{"fact": {"part_no": "PV-42", "part_revision": "B"}}]})
    db.add(report)

    async def document(kind, drawing="B", approved=True):
        doc = FMEADocument(**coordinates, fmea_type=kind, document_no=str(uuid4()),
            graph_data={"nodes": [], "edges": [], "metadata": {"drawing_revision": drawing}},
            title="PV-42", status="approved" if approved else "draft")
        db.add(doc)
        await db.flush()
        if approved:
            await _create_fmea_version_no_commit(db, doc, "approve", None, actor)
        return doc

    design = await document("DFMEA")
    process = await document("PFMEA")
    unrelated = await document("PFMEA")
    wrong = await document("DFMEA", "A")
    draft = await document("PFMEA", approved=False)
    project = APQPProject(**coordinates, created_by=actor, project_code="A-42", project_name="泵体", product_name="泵体",
        plan_data={"part_no": "PV-42", "drawing_revision": "B"}, dfmea_id=design.fmea_id, pfmea_id=draft.fmea_id)
    plan = ControlPlan(**coordinates, created_by=actor, document_no="CP-42", title="密封圈", part_no="PV-42", drawing_rev="B",
        fmea_ref_id=process.fmea_id, approved_by=actor, approved_at=datetime.now(UTC), status="approved")
    db.add_all([project, plan])
    await db.flush()

    async def choices():
        await db.flush()
        return await mapping.candidates(db, scope, report)

    assert set(await choices()) == {design.fmea_id}
    await stage_cp_version(db, plan, "approve", "量产", actor)
    visible = await choices()
    assert set(visible) == {design.fmea_id, process.fmea_id}
    assert "APQP A-42" in visible[design.fmea_id].basis.label
    assert "CP-42" in visible[process.fmea_id].basis.label
    assert not visible[process.fmea_id].display([], True)["enrolled"]
    report.fmea_ref_id = unrelated.fmea_id
    assert "直接关联" in (await choices())[unrelated.fmea_id].basis.label
    report.fmea_ref_id = None
    project.dfmea_id = wrong.fmea_id
    assert set(await choices()) == {process.fmea_id}
    project.dfmea_id = design.fmea_id
    project.plan_data = {"part_no": "PV-42", "drawing_revision": "A"}
    assert set(await choices()) == {process.fmea_id}

    link = visible[process.fmea_id]
    choice = SimpleNamespace(fmeaId=process.fmea_id, versionId=link.target.version_id,
                             token=link.token, confirm=True)
    await _create_fmea_version_no_commit(db, process, "approve", "新版", actor)
    with pytest.raises(ValueError):
        await mapping.record(db, scope, report, choice)
    link = (await choices())[process.fmea_id]
    choice.versionId, choice.token = link.target.version_id, link.token
    await mapping.record(db, scope, report, choice)
    with pytest.raises(ValueError):
        await mapping.record(db, scope, report, choice)
    linked = (await choices())[process.fmea_id]
    assert linked.mapping_id and linked.last.actor_id == actor
    assert await db.scalar(select(AuditLog.log_id).where(AuditLog.record_id == linked.mapping_id,
        AuditLog.action == "FMEA_IMPACT_MAPPING"))
    await db.execute(update(RolePermission).where(RolePermission.role_id == admin_user.role_id,
        RolePermission.module == "planning").values(permission_level=0))
    assert not await choices()
    with pytest.raises(PermissionError):
        await mapping.require_mapping(db, scope, report, link.target)
    with pytest.raises(IntegrityError):
        await db.execute(update(FmeaImpactMapping).where(FmeaImpactMapping.mapping_id == linked.mapping_id)
            .values(confirmed=False))
