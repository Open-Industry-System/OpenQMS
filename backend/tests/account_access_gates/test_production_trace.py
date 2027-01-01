"""Cross-system evidence and independent knowledge authority, with real PostgreSQL."""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select, text, update

from app.core.deps import RequestScope
from app.core.factory_scope import FactoryScope, ProductLineScope
from app.models.erp import ERPConnection, ERPPurchaseOrder, ERPSupplier, ERPSyncJob
from app.models.knowledge_entry import KnowledgeEntry
from app.models.mes import MESProductionOrder, MESScrapRecord, MESSyncJob
from app.models.plm import PLMPart, PLMSyncJob
from app.models.role import RolePermission, UserProductLine
from app.services.plm_service import PLMIngestionService
from app.services.production_trace import recheck_trace, trace_lot
from tests.account_access_gates.production_sample import seed_trace
from tests.capa.outcome_review_support import review_case, review_http_client  # noqa: F401
from tests.capa.test_capa_outcome_decision import decision_provider, expectation  # noqa: F401

pytestmark = pytest.mark.requires_db
URL = "/api/erp/production-trace"


def grant(db, role, *modules):
    db.add_all(RolePermission(role_id=role, module=name, permission_level=1) for name in modules)


@pytest.fixture
async def sample(auth_case):
    case = auth_case
    for user in ("viewer", "engineer", "other_factory"):
        grant(case.db, case.users[user].role_id, "erp", "mes", "plm")
    await seed_trace(case.db, case.factory_id, case.line, case.engineer_id)
    return case


async def query(case, user="engineer", **params):
    res = await case.api.get(URL, headers=case.headers[user], params={"lot_no": "L1120", **params})
    assert res.status_code == 200, res.text
    assert res.headers["cache-control"] == "no-store"
    assert "PRIVATE" not in res.text and "unit_price" not in res.text
    return res.json()["groups"]


async def test_trace_admission_and_history(sample):
    case = sample
    [group] = await query(case, product_line_code=case.line)
    assert not group["gaps"] and not group["lessons"]
    assert {s["state"] for s in group["sync"]} == {"current"}
    rows = {f["kind"]: f for f in group["facts"]}
    assert all(f["source_id"] and len(f["version"]) == 64 for f in rows.values())
    data = {k: f["fields"] for k, f in rows.items()}
    assert data["purchase"]["receipt_no"] == "GR-2026-1120" and data["purchase"]["received_quantity"] == "500"
    assert data["supplier"]["supplier_code"] == "SUP-0028"
    assert data["inspection"]["defect_qty"] == 3
    assert data["order"]["production_lot"] == "P1123" and data["order"]["equipment_code"] == "F-03"
    assert data["defect"]["defect_qty"] == 12 and data["defect"]["equipment_code"] == "LT-07"
    assert data["drawing"]["revision"] == "Rev.A" and data["change"]["to_revision"] == "Rev.B"
    assert rows["drawing"]["parent_id"] == rows["defect"]["parent_id"] == rows["order"]["source_id"]
    assert await query(case, "viewer") == await query(case, "other_factory") == await query(case, lot_no="none") == []
    assert await query(case, product_line_code=case.other_line_code) == []
    assert (await case.api.get(URL, headers=case.manager, params={"lot_no": "L1120"})).status_code == 403
    assert (await case.api.get(URL, headers=case.engineer, params={"lot_no": " "})).status_code == 422


async def test_trace_withdraws_counts_after_iqc_amendment(sample):
    scope = RequestScope(FactoryScope([sample.factory_id], sample.factory_id), sample.factory_id,
                         ProductLineScope("EXPLICIT", [sample.line]), sample.users["engineer"])
    original = await trace_lot(sample.db, scope, "L1120")
    [initial] = [f for f in original.groups[0].facts if f.kind == "inspection"]
    assert initial.fields["defect_qty"] == 3 and "amendment_id" not in initial.fields
    previous = original
    for revision, before, after in [(1, 3, 1), (2, 1, 3)]:
        response = await sample.api.post(
            f"/api/iqc/inspections/{initial.source_id}/amendments", headers=sample.manager,
            json={"reason": "计数已核对 PRIVATE", "change": {"sample_defect_qty": {"before": before, "after": after}},
                  "affected_lot": "L1120", "evidence_ref": f"PRIVATE-COUNT-{revision}", "expected_revision": revision - 1},
        )
        assert response.status_code == 200, response.text
        with pytest.raises(PermissionError):
            await recheck_trace(sample.db, scope, previous)
        [group] = await query(sample)
        [inspection] = [f for f in group["facts"] if f["kind"] == "inspection"]
        fields = inspection["fields"]
        assert fields["defect_qty"] == after and fields["result"] == "rejected"
        assert fields["amendment_id"] == response.json()["amendment_id"]
        assert fields["amendment_revision"] == revision and fields["amended_at"]
        assert inspection["version"] != initial.version
        previous = await trace_lot(sample.db, scope, "L1120")
    with pytest.raises(PermissionError):
        await recheck_trace(sample.db, scope, original)


async def test_trace_same_lot_in_two_tenants(auth_tenants):
    for case in auth_tenants:
        db = case.db
        assert (await db.scalar(text("select current_schema()"))).startswith("tenant_authgate")
        for model in (ERPConnection, ERPPurchaseOrder, ERPSupplier, ERPSyncJob):
            name = model.__tablename__
            await db.execute(text(f'CREATE TABLE "{name}" (LIKE public."{name}" INCLUDING ALL)'))
        grant(db, case.users["engineer"].role_id, "erp")
        conn = ERPConnection(factory_id=case.factory_id, product_line_code=case.line, created_by=case.engineer_id,
                             name="tenant ERP", connector_type="rest")
        db.add(conn)
        await db.flush()
        db.add(ERPPurchaseOrder(factory_id=case.factory_id, product_line_code=case.line,
                                connection_id=conn.connection_id, external_id="1", lot_no="L1120",
                                po_number=case.line, material_code="MAT-SR42"))
        await db.commit()
    for case in auth_tenants:
        [group] = await query(case)
        assert [f["fields"]["po_number"] for f in group["facts"]] == [case.line]


async def test_trace_missing_join_stale_and_failed_sync(sample):
    db = sample.db
    await db.execute(update(MESProductionOrder).where(MESProductionOrder.product_line_code == sample.line)
                     .values(mes_raw_data={"input_lots": [{"lot_no": "L1120", "material_code": "other"},
                                                         {"lot_no": "other", "material_code": "MAT-SR42"}]}))
    await db.execute(update(MESSyncJob).where(MESSyncJob.factory_id == sample.factory_id)
                     .values(status="failed", error_message="PRIVATE"))
    [group] = await query(sample)
    assert [f["kind"] for f in group["facts"]] == ["purchase", "supplier", "inspection"]
    assert any("投入工单" in gap for gap in group["gaps"])
    assert all(s["state"] == "unavailable" for s in group["sync"] if s["system"] == "MES")


async def test_trace_no_current_revision_fallback_or_overlap(sample):
    db = sample.db
    await db.execute(update(PLMSyncJob).where(PLMSyncJob.factory_id == sample.factory_id)
                     .values(next_run_at=datetime.now(UTC) - timedelta(days=1)))
    part = await db.scalar(select(PLMPart).where(PLMPart.product_line_code == sample.line, PLMPart.revision == "Rev.A"))
    for start in ("2026-11-29T00:00:00Z", "2026-01-01", None):
        part.plm_raw_data = dict(part.plm_raw_data, effective_from=start)
        await db.flush()
        [group] = await query(sample)
        assert all(s["state"] == "stale" for s in group["sync"] if s["system"] == "PLM")
        assert any("无法唯一" in x for x in group["gaps"])
        assert not any(f["kind"] == "drawing" for f in group["facts"])
        assert any(f["kind"] == "change" for f in group["facts"])
    part.plm_raw_data = dict(part.plm_raw_data, effective_from="2026-01-01T00:00:00Z", effective_to=None)
    await db.flush()
    await db.execute(update(MESProductionOrder).where(MESProductionOrder.product_line_code == sample.line)
                     .values(started_at=datetime(2026, 11, 25, 16, tzinfo=UTC)))
    [group] = await query(sample)
    assert not any(f["kind"] == "drawing" for f in group["facts"])
    part.plm_raw_data = dict(part.plm_raw_data, effective_to="2026-11-26T00:00:00+08:00")
    await db.flush()
    [group] = await query(sample)
    assert [f["fields"]["revision"] for f in group["facts"] if f["kind"] == "drawing"] == ["Rev.B"]
    assert not any(f["kind"] == "change" for f in group["facts"])


async def test_trace_rechecks_authority_and_versions(sample):
    db, user = sample.db, sample.users["engineer"]
    scope = RequestScope(FactoryScope([sample.factory_id], sample.factory_id), sample.factory_id,
                         ProductLineScope("EXPLICIT", [sample.line]), user)
    previous = await trace_lot(db, scope, "L1120")
    assert await recheck_trace(db, scope, previous) == previous
    await db.execute(update(ERPSupplier).where(ERPSupplier.factory_id == sample.factory_id).values(name="变更后"))
    with pytest.raises(PermissionError):
        await recheck_trace(db, scope, previous)
    previous = await trace_lot(db, scope, "L1120")
    await db.execute(delete(RolePermission).where(RolePermission.role_id == user.role_id,
                                                  RolePermission.module.in_(["supplier", "mes"])))
    with pytest.raises(PermissionError):
        await recheck_trace(db, scope, previous)
    [group] = await query(sample)
    assert [f["kind"] for f in group["facts"]] == ["purchase"]
    assert not group["gaps"] and [s["data_type"] for s in group["sync"]] == ["purchase_orders"]
    await db.execute(delete(UserProductLine).where(UserProductLine.user_id == user.user_id))
    assert not (await trace_lot(db, scope, "L1120")).groups


async def test_trace_requires_explicit_revision_and_production_time(sample):
    db = sample.db
    part = await db.scalar(select(PLMPart).where(PLMPart.product_line_code == sample.line))
    with pytest.raises(ValueError, match="明确版本"):
        await PLMIngestionService(db).ingest(dict(
            data_type="part", connection_id=part.connection_id, part_number=part.part_number,
            effective_from="2026-01-01T00:00:00Z", effective_to=None, drawing_no="DWG-MISSING",
        ))
    await db.execute(update(MESProductionOrder).where(MESProductionOrder.product_line_code == sample.line)
                     .values(started_at=None))
    [group] = await query(sample)
    assert any("实际开工时间" in reason for reason in group["gaps"])
    assert not any(f["kind"] in ("change", "drawing") for f in group["facts"])


async def test_trace_recommends_reviewed_action_only(review_case, review_http_client, decision_provider):  # noqa: F811
    case = review_case
    async with case.session_factory() as db:
        report = await case.report(db)
        report.d2_description = "密封装配后气密异常"
        report.gate_evidence = {"part_no": "MAT-SR42", "lot_no": "L1106"}
        grant(db, case.owned_ids["role_id"], "erp", "mes", "plm", "supplier", "knowledge_graph")
        await db.commit()
    seen = await expectation(case)
    res = await review_http_client.post(f"/api/capa/{case.report_id}/advance",
        json={"target_state": "D8_CLOSURE", **seen})
    assert res.status_code == 200, res.text
    async with case.session_factory() as db:
        scope = await case.scope(db)
        await seed_trace(db, case.factory_id, case.product_line_code, case.actor_id)
        traced = await trace_lot(db, scope, "L1120")
        [lesson] = traced.groups[0].lessons
        assert lesson.report_id == case.report_id and lesson.revision == seen["expected_outcome_revision"]
        assert lesson.action == "更换扭矩控制工具" and lesson.verification == "实施后复测合格"
        assert lesson.symptom == "气密异常"
        assert any(f.source_id == lesson.evidence_id and f.kind == "defect" for f in traced.groups[0].facts)
        for name in ("knowledge_graph", "capa"):
            perm = await db.scalar(select(RolePermission).where(RolePermission.role_id == scope.user.role_id,
                                                               RolePermission.module == name))
            saved = perm.permission_level
            perm.permission_level = 0
            await db.flush()
            assert not (await trace_lot(db, scope, "L1120")).groups[0].lessons
            with pytest.raises(PermissionError):
                await recheck_trace(db, scope, traced)
            perm.permission_level = saved
            await db.flush()
        entry = await db.get(KnowledgeEntry, lesson.entry_id)
        defect = await db.get(MESScrapRecord, lesson.evidence_id)
        report = await case.report(db)
        for obj, key, value in [(entry, "status", "superseded"), (defect, "defect_qty", 0),
                                (defect, "defect_type", "外观划伤"), (report, "status", "D4_ROOT_CAUSE"),
                                (report, "d6_verification", "未签核的变化")]:
            saved = getattr(obj, key)
            setattr(obj, key, value)
            await db.flush()
            assert not (await trace_lot(db, scope, "L1120")).groups[0].lessons
            setattr(obj, key, saved)
            await db.flush()
