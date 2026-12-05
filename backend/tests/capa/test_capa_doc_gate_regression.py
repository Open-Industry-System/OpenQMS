"""Regression tests for 终审第七轮 findings (US-E2E-01.7).

Covers the four paths the reviewer called out as untested:
1. regenerate (P0#1) — same CAPA can generate twice; old row is demoted
2. wrong-field update does not count as coverage (P0#2)
3. no-baseline new document does not crash _compute_input_hash (P0#3)
4. CP modify/delete coverage uses item_id + field (P1#4)
Plus empty-list LLM → done → confirm_no_affected (P1#5).
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone, timedelta

import pytest
from sqlalchemy import select, text

from tests.capa.doc_gate_lock_support import assert_lock_wait

from app.models.audit import AuditLog
from app.models.capa_doc_gate import CapaDocgAnalysis, CapaDocgDecision
from app.services import capa_doc_gate_service
from app.services.capa_doc_gate_service import (
    _build_allowlist,
    _compute_input_hash,
    _match_key_point,
    _validate_and_backfill,
    _validate_key_point,
)


# ---------------------------------------------------------------------------
# P0#1: regenerate does not hit UNIQUE(capa_id, factory_id)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_regenerate_succeeds_without_unique_violation(db, capa_d8_gate_with_docs, docg_llm_mock):
    """Same CAPA can generate twice. Old row is demoted (is_current=false); new is current."""
    capa, user = capa_d8_gate_with_docs
    docg_llm_mock.return_value = {
        "affected_docs": [
            {
                "doc_id": str(capa.fmea_ref_id),
                "key_points": [
                    {
                        "target_kind": "fmea_node",
                        "expected_action": "modify",
                        "field": "prevention_control",
                        "target_key": "node-1",
                    }
                ],
                "update_suggestion": "建议更新预防控制",
            }
        ]
    }
    r1 = await capa_doc_gate_service.generate_impact_analysis(db, capa, user.user_id)
    assert r1["status"] == "done"
    first = await db.get(CapaDocgAnalysis, uuid.UUID(r1["analysis_id"]))
    assert first.is_current is True
    assert first.affected_docs and first.analysis_input_hash
    assert first.llm_available is True
    r2 = await capa_doc_gate_service.generate_impact_analysis(db, capa, user.user_id)
    assert r2["status"] == "done"
    # Exactly one is_current
    currents = (await db.execute(
        select(CapaDocgAnalysis).where(
            CapaDocgAnalysis.capa_id == capa.report_id, CapaDocgAnalysis.is_current == True
        )
    )).scalars().all()
    assert len(currents) == 1
    assert str(currents[0].analysis_id) == r2["analysis_id"]
    # Old row still present (history retained)
    all_rows = (await db.execute(
        select(CapaDocgAnalysis).where(CapaDocgAnalysis.capa_id == capa.report_id)
    )).scalars().all()
    assert len(all_rows) == 2
    demoted = [r for r in all_rows if not r.is_current]
    assert len(demoted) == 1
    assert demoted[0].status == "done"  # demoted, not deleted


# ---------------------------------------------------------------------------
# P0#2: field-level coverage — wrong field does not cover
# ---------------------------------------------------------------------------


def test_match_key_point_requires_field_in_changes():
    """modify requires the requested field to appear in the diff changes, not just node identity."""
    # Diff has node-1 modified on description (wrong field)
    diff = {
        "modified_nodes": [
            {"node_id": "node-1", "changes": [{"field": "description", "old": "a", "new": "b"}], "impact_chain": []}
        ],
        "added_nodes": [],
        "deleted_nodes": [],
    }
    kp = {"expected_action": "modify", "target_kind": "fmea_node",
          "field": "prevention_control", "target_key": "node-1"}
    assert _match_key_point(kp, diff, latest=None, doc_type="fmea") is False

    # Same node, correct field → covered
    diff["modified_nodes"][0]["changes"] = [{"field": "prevention_control", "old": "a", "new": "b"}]
    assert _match_key_point(kp, diff, latest=None, doc_type="fmea") is True


def test_validate_key_point_rejects_field_outside_allowlist():
    """modify with a field not in existing_targets.allowed_fields → validation error."""
    cand = {
        "doc_type": "fmea",
        "existing_targets": [
            {"target_kind": "fmea_node", "target_key": "node-1",
             "allowed_fields": ["prevention_control", "detection_control", "name"]}
        ],
        "add_anchors": [],
        "baseline_version": {"major": 1, "minor": 0, "sha256": "x"},
    }
    kp = {"expected_action": "modify", "target_kind": "fmea_node",
          "field": "description", "target_key": "node-1"}
    err = _validate_key_point(kp, cand)
    assert err is not None
    assert "field" in err


def test_validate_key_point_rejects_unknown_target_key():
    """modify of a target_key not in existing_targets.

    Single existing target is recovered (small-model garbage keys); multi-target
    with no unique field match still rejects with allowlist error.
    """
    # Single existing target → recover to the only candidate
    cand_one = {
        "doc_type": "fmea",
        "existing_targets": [
            {"target_kind": "fmea_node", "target_key": "node-1",
             "allowed_fields": ["prevention_control"]}
        ],
        "add_anchors": [],
        "baseline_version": {"major": 1, "minor": 0, "sha256": "x"},
    }
    kp = {"expected_action": "modify", "target_kind": "fmea_node",
          "field": "prevention_control", "target_key": "node-unknown"}
    assert _validate_key_point(kp, cand_one) is None
    assert kp["target_key"] == "node-1"

    # Multi existing + ambiguous field → reject
    cand_multi = {
        "doc_type": "fmea",
        "existing_targets": [
            {"target_kind": "fmea_node", "target_key": "node-1",
             "allowed_fields": ["prevention_control"]},
            {"target_kind": "fmea_node", "target_key": "node-2",
             "allowed_fields": ["prevention_control"]},
        ],
        "add_anchors": [],
        "baseline_version": {"major": 1, "minor": 0, "sha256": "x"},
    }
    kp2 = {"expected_action": "modify", "target_kind": "fmea_node",
           "field": "prevention_control", "target_key": "node-unknown"}
    err = _validate_key_point(kp2, cand_multi)
    assert err is not None
    assert "allowlist" in err or "target_key" in err


# ---------------------------------------------------------------------------
# P0#3: no-baseline new document does not crash _compute_input_hash
# ---------------------------------------------------------------------------


def test_compute_input_hash_handles_none_baseline():
    """baseline_version=None (new document after CAPA) must not AttributeError."""
    class FakeCapa:
        factory_id = uuid.uuid4()
        product_line_code = "DC-DC-100"
        d4_root_cause = "rc"
        d5_correction = "c"
        d7_prevention = "p"
        severity = "serious"
        fmea_ref_id = None
        fmea_node_id = None

    candidates = [
        {"doc_type": "fmea", "doc_id": str(uuid.uuid4()),
         "baseline_version_id": None, "baseline_version": None},
        {"doc_type": "control_plan", "doc_id": str(uuid.uuid4()),
         "baseline_version_id": None, "baseline_version": None},
    ]
    h = _compute_input_hash(FakeCapa(), candidates)
    assert isinstance(h, str) and len(h) == 64


# ---------------------------------------------------------------------------
# P1#4: CP modify matches on item_id + field (not source_fmea_node_id alone)
# ---------------------------------------------------------------------------


def test_cp_item_id_primary_modify_product_char_stays_modify():
    """Changing product_characteristic must be modify (not delete+add) when item_id stable."""
    from app.services.capa_doc_gate_service import _diff_cp_items_for_gate, _match_key_point
    v1 = [{"item_id": "iid-1", "source_fmea_node_id": "step-1",
           "product_characteristic": "A", "process_characteristic": "", "control_method": "X"}]
    v2 = [{"item_id": "iid-1", "source_fmea_node_id": "step-1",
           "product_characteristic": "B", "process_characteristic": "", "control_method": "X"}]
    d = _diff_cp_items_for_gate(v1, v2)
    assert d["deleted_items"] == []
    assert d["added_items"] == []
    assert len(d["modified_items"]) == 1
    assert any(c["field"] == "product_characteristic" for c in d["modified_items"][0]["changes"])
    kp = {"expected_action": "modify", "target_kind": "cp_item",
          "field": "product_characteristic", "target_key": "iid-1"}
    assert _match_key_point(kp, {"items": d}, latest=None, doc_type="control_plan") is True
    # must NOT be covered as delete
    kp_del = {"expected_action": "delete", "target_kind": "cp_item",
              "field": "control_method", "target_key": "iid-1"}
    assert _match_key_point(kp_del, {"items": d}, latest=None, doc_type="control_plan") is False


def test_cp_full_rebuild_same_content_is_delete_and_add_not_modify():
    """Delete-all + recreate with same fingerprint must NOT be modify (no heuristic remap)."""
    from app.services.capa_doc_gate_service import _diff_cp_items_for_gate, _match_key_point
    v1 = [{"item_id": "old-id", "source_fmea_node_id": "node-5",
           "product_characteristic": "char-a", "process_characteristic": "",
           "control_method": "A"}]
    v2 = [{"item_id": "new-id", "source_fmea_node_id": "node-5",
           "product_characteristic": "char-a", "process_characteristic": "",
           "control_method": "B"}]
    d = _diff_cp_items_for_gate(v1, v2)
    assert len(d["deleted_items"]) == 1
    assert len(d["added_items"]) == 1
    assert d["modified_items"] == []
    kp = {"expected_action": "modify", "target_kind": "cp_item",
          "field": "control_method", "target_key": "old-id"}
    assert _match_key_point(kp, {"items": d}, latest=None, doc_type="control_plan") is False
    kp_del = {"expected_action": "delete", "target_kind": "cp_item",
              "field": "control_method", "target_key": "old-id"}
    assert _match_key_point(kp_del, {"items": d}, latest=None, doc_type="control_plan") is True


def test_cp_full_rebuild_two_rows_unique_fp_still_delete_and_add():
    """Zero shared ids + unique fingerprints is STILL delete+add (no legacy remap at all)."""
    from app.services.capa_doc_gate_service import _diff_cp_items_for_gate
    v1 = [
        {"item_id": "old-a", "source_fmea_node_id": "s1",
         "product_characteristic": "pa", "process_characteristic": "", "control_method": "A"},
        {"item_id": "old-b", "source_fmea_node_id": "s2",
         "product_characteristic": "pb", "process_characteristic": "", "control_method": "B"},
    ]
    v2 = [
        {"item_id": "new-a", "source_fmea_node_id": "s1",
         "product_characteristic": "pa", "process_characteristic": "", "control_method": "A2"},
        {"item_id": "new-b", "source_fmea_node_id": "s2",
         "product_characteristic": "pb", "process_characteristic": "", "control_method": "B"},
    ]
    d = _diff_cp_items_for_gate(v1, v2)
    assert len(d["deleted_items"]) == 2
    assert len(d["added_items"]) == 2
    assert d["modified_items"] == []


def test_cp_sibling_empty_fingerprint_pure_delete_and_add():
    """Empty fingerprints under full rebuild = pure delete+add (no remap)."""
    from app.services.capa_doc_gate_service import _diff_cp_items_for_gate
    a = {"item_id": "ia", "source_fmea_node_id": "step-1",
         "product_characteristic": "", "process_characteristic": "", "control_method": "A"}
    b = {"item_id": "ib", "source_fmea_node_id": "step-1",
         "product_characteristic": "", "process_characteristic": "", "control_method": "B"}
    a2 = {"item_id": "ia2", "source_fmea_node_id": "step-1",
          "product_characteristic": "", "process_characteristic": "", "control_method": "A"}
    b2 = {"item_id": "ib2", "source_fmea_node_id": "step-1",
          "product_characteristic": "", "process_characteristic": "", "control_method": "B"}
    d = _diff_cp_items_for_gate([a, b], [a2, b2])
    assert len(d["deleted_items"]) == 2
    assert len(d["added_items"]) == 2
    assert d["modified_items"] == []


def test_cp_sibling_items_same_source_delete_one():
    """Two items under same source with distinct product_char: deleting one works via item_id."""
    from app.services.capa_doc_gate_service import _diff_cp_items_for_gate, _match_key_point
    a = {"item_id": "ia", "source_fmea_node_id": "step-1",
         "product_characteristic": "char-a", "process_characteristic": "", "control_method": "A"}
    b = {"item_id": "ib", "source_fmea_node_id": "step-1",
         "product_characteristic": "char-b", "process_characteristic": "", "control_method": "B"}
    d = _diff_cp_items_for_gate([a, b], [b])
    assert len(d["deleted_items"]) == 1
    assert d["deleted_items"][0]["item_id"] == "ia"
    kp = {"expected_action": "delete", "target_kind": "cp_item",
          "field": "control_method", "target_key": "ia"}
    assert _match_key_point(kp, {"items": d}, latest=None, doc_type="control_plan") is True


@pytest.mark.asyncio
async def test_record_gate_waiver_inserts_passed_with_items(db, capa_with_cp_blocked_modify):
    """Structured waiver flips blocked→passed + waiver_items + DOC_GATE_WAIVER audit."""
    from app.models.capa_doc_gate import CapaDocgDecision
    from app.services import capa_doc_gate_service
    capa, user, cp, tk, field = capa_with_cp_blocked_modify
    await capa_doc_gate_service.run_audit(db, capa, user.user_id)
    result = await capa_doc_gate_service.record_gate_waiver(
        db, capa, "lineage break accepted: delete+add intentional",
        [{"doc_type": "control_plan", "doc_id": str(cp.cp_id),
          "target_key": tk, "field": field}],
        user.user_id,
    )
    assert result["decision"] == "passed"
    assert "lineage break" in result["waiver_reason"]
    assert result["waiver_items"][0]["target_key"] == tk
    dec = (await db.execute(
        select(CapaDocgDecision).order_by(CapaDocgDecision.revision.desc())
    )).scalars().first()
    assert dec.decision == "passed"
    assert dec.waiver_reason is not None
    assert dec.waiver_items and dec.waiver_items[0]["target_key"] == tk
    assert dec.no_affected_confirmed is False
    audits = (await db.execute(select(AuditLog).where(AuditLog.action == "DOC_GATE_WAIVER"))).scalars().all()
    assert len(audits) == 1


@pytest.mark.asyncio
async def test_waiver_rejects_version_created_after_audit(db, capa_with_cp_blocked_modify):
    """Waiver must bind to the audited version, not a later still-broken version."""
    from app.models.control_plan_version import ControlPlanVersion
    from app.services.version_service import compute_pg_jsonb_hash

    capa, user, cp, tk, field = capa_with_cp_blocked_modify
    await capa_doc_gate_service.run_audit(db, capa, user.user_id)

    items = [{
        "item_id": "post-audit-item",
        "source_fmea_node_id": "s1",
        "product_characteristic": "x",
        "control_method": "m-post-audit",
    }]
    header = {}
    sha = await compute_pg_jsonb_hash(db, {"header": header, "items": items})
    db.add(ControlPlanVersion(
        version_id=uuid.uuid4(),
        cp_id=cp.cp_id,
        factory_id=capa.factory_id,
        major_no=1,
        minor_no=2,
        header_snapshot=header,
        items_snapshot=items,
        sha256_hash=sha,
        change_type="minor",
        change_summary="created after blocked audit",
        created_by=user.user_id,
        created_at=datetime.now(timezone.utc),
    ))
    await db.flush()

    with pytest.raises(ValueError, match="审核后文档已变更"):
        await capa_doc_gate_service.record_gate_waiver(
            db,
            capa,
            "accept audited lineage break",
            [{
                "doc_type": "control_plan",
                "doc_id": str(cp.cp_id),
                "target_key": tk,
                "field": field,
            }],
            user.user_id,
        )


@pytest.mark.asyncio
async def test_waiver_rejects_truncated_audit_coverage(db, capa_with_cp_blocked_modify):
    """A truncated audit batch cannot hide an uncovered analysis keypoint."""
    from app.models.capa_doc_gate import CapaDocgAudit

    capa, user, cp, tk, field = capa_with_cp_blocked_modify
    audit_result = await capa_doc_gate_service.run_audit(db, capa, user.user_id)
    audit = (await db.execute(
        select(CapaDocgAudit).where(
            CapaDocgAudit.audit_run_id == uuid.UUID(audit_result["audit_run_id"])
        )
    )).scalar_one()
    audit.coverage = []
    await db.flush()

    with pytest.raises(ValueError, match="审核覆盖明细不完整"):
        await capa_doc_gate_service.record_gate_waiver(
            db,
            capa,
            "must not waive truncated evidence",
            [{
                "doc_type": "control_plan",
                "doc_id": str(cp.cp_id),
                "target_key": tk,
                "field": field,
            }],
            user.user_id,
        )


@pytest.mark.asyncio
async def test_version_creation_waits_for_waiver_decision_commit(sessionmaker):
    """Production CP version creation cannot slip validation→decision commit."""
    from app.models.capa import CAPAEightD
    from app.models.capa_doc_gate import CapaDocgAnalysis, CapaDocgAudit, CapaDocgDecision
    from app.models.control_plan import ControlPlan
    from app.models.control_plan_version import ControlPlanVersion
    from app.models.factory import Factory
    from app.models.role import RoleDefinition
    from app.models.user import User
    from app.services.capa_doc_gate_waiver import prepare_structured_waiver
    from app.services.version_service import compute_pg_jsonb_hash, create_cp_version

    suffix = uuid.uuid4().hex[:10]
    factory_id, role_id, user_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    capa_id, cp_id, analysis_id, audit_run_id = (
        uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    )
    baseline_id, audited_id = uuid.uuid4(), uuid.uuid4()
    baseline_items = [{"item_id": "old-item", "control_method": "old"}]
    audited_items = [{"item_id": "new-item", "control_method": "new"}]
    key_point = {
        "target_kind": "cp_item", "expected_action": "modify",
        "field": "control_method", "target_key": "old-item",
    }

    async with sessionmaker() as seed:
        seed.add(Factory(id=factory_id, code=f"W{suffix}", name="Waiver lock factory"))
        seed.add(RoleDefinition(
            id=role_id, role_key=f"waiver_lock_{suffix}", name_zh="豁免锁",
            name_en="Waiver lock", is_system=False, is_editable=True, is_active=True,
        ))
        await seed.flush()
        seed.add(User(
            user_id=user_id, username=f"waiver_lock_{suffix}",
            display_name="Waiver lock", email=f"{suffix}@example.com",
            password_hash="test", role_id=role_id, legacy_role="quality_engineer",
            is_active=True, factory_id=factory_id,
        ))
        await seed.flush()
        seed.add(CAPAEightD(
            report_id=capa_id, document_no=f"CAPA-LOCK-{suffix}", title="lock",
            product_line_code="LOCK-LINE", factory_id=factory_id,
            status="D8_GATE_PENDING", severity="serious", created_by=user_id,
            created_at=datetime.now(timezone.utc) - timedelta(days=1),
        ))
        seed.add(ControlPlan(
            cp_id=cp_id, document_no=f"CP-LOCK-{suffix}", title="lock",
            product_line_code="LOCK-LINE", factory_id=factory_id,
            status="approved", created_by=user_id,
        ))
        await seed.flush()
        baseline_sha = await compute_pg_jsonb_hash(
            seed, {"header": {}, "items": baseline_items}
        )
        audited_sha = await compute_pg_jsonb_hash(
            seed, {"header": {}, "items": audited_items}
        )
        seed.add_all([
            ControlPlanVersion(
                version_id=baseline_id, cp_id=cp_id, factory_id=factory_id,
                major_no=1, minor_no=0, header_snapshot={}, items_snapshot=baseline_items,
                sha256_hash=baseline_sha, change_type="approve", created_by=user_id,
                created_at=datetime.now(timezone.utc) - timedelta(days=2),
            ),
            ControlPlanVersion(
                version_id=audited_id, cp_id=cp_id, factory_id=factory_id,
                major_no=1, minor_no=1, header_snapshot={}, items_snapshot=audited_items,
                sha256_hash=audited_sha, change_type="minor", created_by=user_id,
                created_at=datetime.now(timezone.utc),
            ),
        ])
        affected_docs = [{
            "doc_type": "control_plan", "doc_id": str(cp_id), "doc_name": "lock",
            "baseline_version_id": str(baseline_id),
            "baseline_version": {"major": 1, "minor": 0, "sha256": baseline_sha},
            "key_points": [key_point], "update_suggestion": "lock",
        }]
        seed.add(CapaDocgAnalysis(
            analysis_id=analysis_id, capa_id=capa_id, factory_id=factory_id,
            is_current=True, status="done", affected_docs=affected_docs,
            analysis_input_hash="a" * 64, llm_available=True,
            completed_at=datetime.now(timezone.utc), generated_by=user_id,
        ))
        await seed.flush()
        seed.add(CapaDocgAudit(
            analysis_id=analysis_id, audit_run_id=audit_run_id, factory_id=factory_id,
            doc_type="control_plan", doc_id=cp_id, doc_name="lock", status="incomplete",
            version_before={"version_id": str(baseline_id), "sha256": baseline_sha},
            version_after={"version_id": str(audited_id), "sha256": audited_sha},
            version_bump=True,
            coverage=[{"key_point": key_point, "covered": False, "evidence": ""}],
            covered_count=0, total_count=1, audited_by=user_id,
        ))
        seed.add(CapaDocgDecision(
            analysis_id=analysis_id, audit_run_id=audit_run_id, revision=0,
            factory_id=factory_id, decision="blocked", version_snapshot=[],
            decided_by=user_id,
        ))
        await seed.commit()

    writer_task = None
    try:
        async with sessionmaker() as waiver_session:
            analysis = await waiver_session.get(CapaDocgAnalysis, analysis_id)
            validated, snapshot = await prepare_structured_waiver(
                waiver_session,
                analysis,
                audit_run_id,
                [{
                    "doc_type": "control_plan", "doc_id": str(cp_id),
                    "target_key": "old-item", "field": "control_method",
                }],
            )

            async def _write_version():
                async with sessionmaker() as writer:
                    cp = await writer.get(ControlPlan, cp_id)
                    return await create_cp_version(
                        writer, cp, "minor", "concurrent writer", user_id
                    )

            writer_task = asyncio.create_task(_write_version())
            await assert_lock_wait(
                sessionmaker, writer_task,
                await waiver_session.scalar(text("SELECT pg_backend_pid()")),
            )

            await capa_doc_gate_service._insert_decision(
                waiver_session, analysis_id, factory_id, "passed", user_id,
                datetime.now(timezone.utc), audit_run_id, snapshot,
                waiver_reason="accepted", waiver_items=validated,
            )
            await waiver_session.commit()

        created = await asyncio.wait_for(writer_task, timeout=2)
        assert created.minor_no == 2
    finally:
        if writer_task is not None and not writer_task.done():
            writer_task.cancel()
            await asyncio.gather(writer_task, return_exceptions=True)
        async with sessionmaker() as cleanup:
            # LOCAL teardown privilege applies only to fixture-owned rows below.
            await cleanup.execute(text("SET LOCAL session_replication_role = replica"))
            await cleanup.execute(text(
                "ALTER TABLE control_plan_versions DISABLE TRIGGER trg_cp_version_no_update"
            ))
            for statement in (
                "DELETE FROM audit_logs WHERE operated_by=:uid",
                "DELETE FROM capa_docg_decision WHERE analysis_id=:aid",
                "DELETE FROM capa_docg_audit WHERE analysis_id=:aid",
                "DELETE FROM capa_docg_analysis WHERE analysis_id=:aid",
                "DELETE FROM control_plan_versions WHERE cp_id=:cpid",
                "DELETE FROM control_plans WHERE cp_id=:cpid",
                "DELETE FROM capa_r6_material_versions WHERE report_id=:cid",
                "DELETE FROM capa_eightd WHERE report_id=:cid",
                "DELETE FROM users WHERE user_id=:uid",
                "DELETE FROM role_definitions WHERE id=:rid",
                "DELETE FROM factories WHERE id=:fid",
            ):
                await cleanup.execute(text(statement), {
                    "uid": user_id, "aid": analysis_id, "cpid": cp_id,
                    "cid": capa_id, "rid": role_id, "fid": factory_id,
                })
            await cleanup.execute(text(
                "ALTER TABLE control_plan_versions ENABLE TRIGGER trg_cp_version_no_update"
            ))
            await cleanup.commit()


@pytest.mark.asyncio
async def test_gate_waits_for_concurrent_latest_decision_writer(sessionmaker):
    """Gate must lock analysis, then observe a concurrent newer blocked decision."""
    from app.models.capa import CAPAEightD
    from app.models.capa_doc_gate import CapaDocgAnalysis, CapaDocgDecision
    from app.models.factory import Factory
    from app.models.product_line import ProductLine
    from app.models.role import RoleDefinition
    from app.models.user import User
    from app.services import capa_service
    from app.services.capa_doc_gate_service import _compute_input_hash

    suffix = uuid.uuid4().hex[:10]
    factory_id, role_id, user_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    capa_id, analysis_id = uuid.uuid4(), uuid.uuid4()
    product_line_code = f"DL{suffix[:8]}"

    async with sessionmaker() as seed:
        seed.add(Factory(id=factory_id, code=f"D{suffix}", name="Decision lock factory"))
        seed.add(RoleDefinition(
            id=role_id, role_key=f"decision_lock_{suffix}", name_zh="决策锁",
            name_en="Decision lock", is_system=False, is_editable=True, is_active=True,
        ))
        await seed.flush()
        seed.add(User(
            user_id=user_id, username=f"decision_lock_{suffix}",
            display_name="Decision lock", email=f"decision-{suffix}@example.com",
            password_hash="test", role_id=role_id, legacy_role="quality_engineer",
            is_active=True, factory_id=factory_id,
        ))
        seed.add(ProductLine(
            code=product_line_code, name="Decision lock line", factory_id=factory_id,
        ))
        await seed.flush()
        capa = CAPAEightD(
            report_id=capa_id, document_no=f"CAPA-DEC-{suffix}", title="decision lock",
            product_line_code=product_line_code, factory_id=factory_id,
            status="D8_GATE_PENDING", severity="serious", created_by=user_id,
            created_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
        seed.add(capa)
        await seed.flush()
        seed.add(CapaDocgAnalysis(
            analysis_id=analysis_id, capa_id=capa_id, factory_id=factory_id,
            is_current=True, status="done", affected_docs=[],
            analysis_input_hash=_compute_input_hash(capa, []), llm_available=True,
            completed_at=datetime.now(timezone.utc), generated_by=user_id,
        ))
        await seed.flush()
        seed.add(CapaDocgDecision(
            analysis_id=analysis_id, revision=0, factory_id=factory_id,
            decision="passed", no_affected_confirmed=True, version_snapshot=[],
            decided_by=user_id,
        ))
        await seed.commit()

    gate_task = None
    try:
        async with sessionmaker() as writer:
            await capa_doc_gate_service._insert_decision(
                writer, analysis_id, factory_id, "blocked", user_id,
                datetime.now(timezone.utc), None, [],
            )
            await writer.flush()

            async def _run_gate():
                async with sessionmaker() as gate_session:
                    gate_capa = await gate_session.get(CAPAEightD, capa_id)
                    return await capa_service._d8_doc_gate_gate(gate_session, gate_capa)

            gate_task = asyncio.create_task(_run_gate())
            await assert_lock_wait(
                sessionmaker, gate_task,
                await writer.scalar(text("SELECT pg_backend_pid()")),
            )
            await writer.commit()

        with pytest.raises(ValueError, match="文档门禁未通过：blocked"):
            await asyncio.wait_for(gate_task, timeout=2)
    finally:
        if gate_task is not None and not gate_task.done():
            gate_task.cancel()
            await asyncio.gather(gate_task, return_exceptions=True)
        async with sessionmaker() as cleanup:
            # LOCAL teardown privilege applies only to fixture-owned rows below.
            await cleanup.execute(text("SET LOCAL session_replication_role = replica"))
            for statement in (
                "DELETE FROM capa_docg_decision WHERE analysis_id=:aid",
                "DELETE FROM capa_docg_analysis WHERE analysis_id=:aid",
                "DELETE FROM capa_r6_material_versions WHERE report_id=:cid",
                "DELETE FROM capa_eightd WHERE report_id=:cid",
                "DELETE FROM product_lines WHERE code=:plcode",
                "DELETE FROM users WHERE user_id=:uid",
                "DELETE FROM role_definitions WHERE id=:rid",
                "DELETE FROM factories WHERE id=:fid",
            ):
                await cleanup.execute(text(statement), {
                    "aid": analysis_id, "cid": capa_id, "uid": user_id,
                    "rid": role_id, "fid": factory_id,
                    "plcode": product_line_code,
                })
            await cleanup.commit()


@pytest.mark.asyncio
async def test_normal_passed_gate_blocks_version_writer_until_transition_commit(
    sessionmaker, monkeypatch,
):
    """A normal passed audit holds every snapshotted parent through advance commit."""
    from app.models.capa import CAPAEightD
    from app.models.capa_doc_gate import CapaDocgAnalysis, CapaDocgAudit, CapaDocgDecision
    from app.models.control_plan import ControlPlan
    from app.models.control_plan_version import ControlPlanVersion
    from app.models.factory import Factory
    from app.models.product_line import ProductLine
    from app.models.role import RoleDefinition
    from app.models.user import User
    from app.schemas.capa import AdvanceRequest
    from app.services import capa_service, version_service
    from app.services.capa_doc_gate_service import _build_allowlist, _compute_input_hash
    from app.services.version_service import compute_pg_jsonb_hash, create_cp_version

    suffix = uuid.uuid4().hex[:10]
    factory_id, role_id, user_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    capa_id, cp_id, analysis_id, audit_run_id = (
        uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    )
    baseline_id, audited_id = uuid.uuid4(), uuid.uuid4()
    created_at = datetime.now(timezone.utc) - timedelta(days=1)
    baseline_items = [{"item_id": "item-1", "control_method": "old"}]
    audited_items = [{"item_id": "item-1", "control_method": "audited"}]
    key_point = {
        "target_kind": "cp_item", "expected_action": "modify",
        "field": "control_method", "target_key": "item-1",
    }

    async with sessionmaker() as seed:
        seed.add(Factory(id=factory_id, code=f"G{suffix}", name="Gate lock factory"))
        seed.add(RoleDefinition(
            id=role_id, role_key=f"gate_lock_{suffix}", name_zh="门禁锁",
            name_en="Gate lock", is_system=False, is_editable=True, is_active=True,
        ))
        await seed.flush()
        seed.add(User(
            user_id=user_id, username=f"gate_lock_{suffix}",
            display_name="Gate lock", email=f"gate-{suffix}@example.com",
            password_hash="test", role_id=role_id, legacy_role="quality_engineer",
            is_active=True, factory_id=factory_id,
        ))
        seed.add(ProductLine(
            code=f"GL{suffix[:8]}", name="Gate lock line", factory_id=factory_id,
        ))
        await seed.flush()
        from app.models.factory import UserFactory
        from app.models.role import RolePermission, UserProductLine
        seed.add_all([
            RolePermission(role_id=role_id, module='capa', permission_level=3),
            UserFactory(user_id=user_id, factory_id=factory_id),
            UserProductLine(user_id=user_id, product_line_code=f"GL{suffix[:8]}"),
        ])
        await seed.flush()
        capa = CAPAEightD(
            report_id=capa_id, document_no=f"CAPA-GATE-{suffix}", title="gate lock",
            product_line_code=f"GL{suffix[:8]}", factory_id=factory_id,
            status="D8_GATE_PENDING", severity="serious", created_by=user_id,
            created_at=created_at,
        )
        seed.add(capa)
        seed.add(ControlPlan(
            cp_id=cp_id, document_no=f"CP-GATE-{suffix}", title="gate lock",
            product_line_code=f"GL{suffix[:8]}", factory_id=factory_id,
            status="approved", created_by=user_id,
        ))
        await seed.flush()
        baseline_sha = await compute_pg_jsonb_hash(
            seed, {"header": {}, "items": baseline_items}
        )
        audited_sha = await compute_pg_jsonb_hash(
            seed, {"header": {}, "items": audited_items}
        )
        seed.add_all([
            ControlPlanVersion(
                version_id=baseline_id, cp_id=cp_id, factory_id=factory_id,
                major_no=1, minor_no=0, header_snapshot={}, items_snapshot=baseline_items,
                sha256_hash=baseline_sha, change_type="approve", created_by=user_id,
                created_at=created_at - timedelta(days=1),
            ),
            ControlPlanVersion(
                version_id=audited_id, cp_id=cp_id, factory_id=factory_id,
                major_no=1, minor_no=1, header_snapshot={}, items_snapshot=audited_items,
                sha256_hash=audited_sha, change_type="minor", created_by=user_id,
                created_at=created_at + timedelta(hours=1),
            ),
        ])
        await seed.flush()
        affected_docs = [{
            "doc_type": "control_plan", "doc_id": str(cp_id), "doc_name": "gate lock",
            "baseline_version_id": str(baseline_id),
            "baseline_version": {"major": 1, "minor": 0, "sha256": baseline_sha},
            "key_points": [key_point], "update_suggestion": "update control method",
        }]
        candidates = await _build_allowlist(seed, capa)
        seed.add(CapaDocgAnalysis(
            analysis_id=analysis_id, capa_id=capa_id, factory_id=factory_id,
            is_current=True, status="done", affected_docs=affected_docs,
            analysis_input_hash=_compute_input_hash(capa, candidates), llm_available=True,
            completed_at=datetime.now(timezone.utc), generated_by=user_id,
        ))
        await seed.flush()
        seed.add(CapaDocgAudit(
            analysis_id=analysis_id, audit_run_id=audit_run_id, factory_id=factory_id,
            doc_type="control_plan", doc_id=cp_id, doc_name="gate lock", status="passed",
            version_before={"version_id": str(baseline_id), "sha256": baseline_sha},
            version_after={"version_id": str(audited_id), "sha256": audited_sha},
            version_bump=True,
            coverage=[{"key_point": key_point, "covered": True, "evidence": "v1.1"}],
            covered_count=1, total_count=1, audited_by=user_id,
        ))
        seed.add(CapaDocgDecision(
            analysis_id=analysis_id, audit_run_id=audit_run_id, revision=0,
            factory_id=factory_id, decision="passed",
            version_snapshot=[{
                "doc_type": "control_plan", "doc_id": str(cp_id),
                "version_after_id": str(audited_id), "sha256": audited_sha,
            }],
            decided_by=user_id,
        ))
        await seed.commit()

    gate_blocker = []
    gate_checked = asyncio.Event()
    allow_transition_commit = asyncio.Event()
    writer_reached_parent_lock = asyncio.Event()
    original_gate = capa_service._d8_doc_gate_gate
    original_parent_lock = version_service.lock_version_parent

    async def _pause_after_gate(db, capa, **kwargs):
        await original_gate(db, capa, **kwargs)
        gate_blocker.append(await db.scalar(text("SELECT pg_backend_pid()")))
        gate_checked.set()
        await allow_transition_commit.wait()

    async def _observe_parent_lock(db, doc_type, doc_id):
        if gate_checked.is_set():
            writer_reached_parent_lock.set()
        await original_parent_lock(db, doc_type, doc_id)

    monkeypatch.setattr(capa_service, "_d8_doc_gate_gate", _pause_after_gate)
    monkeypatch.setattr(version_service, "lock_version_parent", _observe_parent_lock)
    gate_task = writer_task = None
    try:
        async def _advance():
            async with sessionmaker() as gate_session:
                gate_capa = await gate_session.get(CAPAEightD, capa_id)
                return await capa_service.advance_capa(
                    gate_session, gate_capa, user_id,
                    AdvanceRequest(target_state="D8_APPROVAL_PENDING"),
                )

        async def _write_version():
            async with sessionmaker() as writer:
                cp = await writer.get(ControlPlan, cp_id)
                return await create_cp_version(
                    writer, cp, "minor", "concurrent after gate", user_id
                )

        gate_task = asyncio.create_task(_advance())
        await asyncio.wait_for(gate_checked.wait(), timeout=2)
        writer_task = asyncio.create_task(_write_version())
        await asyncio.wait_for(writer_reached_parent_lock.wait(), timeout=2)
        await assert_lock_wait(sessionmaker, writer_task, gate_blocker[0])
        allow_transition_commit.set()
        advanced = await asyncio.wait_for(gate_task, timeout=2)
        created = await asyncio.wait_for(writer_task, timeout=2)

        assert advanced.status == "D8_APPROVAL_PENDING"
        assert created.minor_no == 2
    finally:
        allow_transition_commit.set()
        for task in (gate_task, writer_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (gate_task, writer_task) if task is not None),
            return_exceptions=True,
        )
        async with sessionmaker() as cleanup:
            # LOCAL teardown privilege applies only to fixture-owned rows below.
            await cleanup.execute(text("SET LOCAL session_replication_role = replica"))
            await cleanup.execute(text(
                "ALTER TABLE control_plan_versions DISABLE TRIGGER trg_cp_version_no_update"
            ))
            for statement in (
                "DELETE FROM audit_logs WHERE operated_by=:uid",
                "DELETE FROM capa_docg_decision WHERE analysis_id=:aid",
                "DELETE FROM capa_docg_audit WHERE analysis_id=:aid",
                "DELETE FROM capa_docg_analysis WHERE analysis_id=:aid",
                "DELETE FROM control_plan_versions WHERE cp_id=:cpid",
                "DELETE FROM control_plans WHERE cp_id=:cpid",
                "DELETE FROM capa_r6_material_versions WHERE report_id=:cid",
                "DELETE FROM capa_eightd WHERE report_id=:cid",
                "DELETE FROM user_product_lines WHERE user_id=:uid",
                "DELETE FROM user_factories WHERE user_id=:uid",
                "DELETE FROM role_permissions WHERE role_id=:rid",
                "DELETE FROM product_lines WHERE code=:plcode",
                "DELETE FROM users WHERE user_id=:uid",
                "DELETE FROM role_definitions WHERE id=:rid",
                "DELETE FROM factories WHERE id=:fid",
            ):
                await cleanup.execute(text(statement), {
                    "uid": user_id, "aid": analysis_id, "cpid": cp_id,
                    "cid": capa_id, "rid": role_id, "fid": factory_id,
                    "plcode": f"GL{suffix[:8]}",
                })
            await cleanup.execute(text(
                "ALTER TABLE control_plan_versions ENABLE TRIGGER trg_cp_version_no_update"
            ))
            await cleanup.commit()


@pytest.mark.asyncio
async def test_gate_blocks_matching_control_plan_create_until_transition_commit(
    sessionmaker, monkeypatch,
):
    """A new in-scope CP cannot cross the gate's final C9 before advance commits."""
    from app.models.capa import CAPAEightD
    from app.models.capa_doc_gate import CapaDocgAnalysis, CapaDocgDecision
    from app.models.factory import Factory
    from app.models.product_line import ProductLine
    from app.models.role import RoleDefinition
    from app.models.user import User
    from app.schemas.capa import AdvanceRequest
    from app.schemas.control_plan import ControlPlanCreate
    from app.services import capa_service, control_plan_service, product_line_service
    from app.services.capa_doc_gate_service import _compute_input_hash

    suffix = uuid.uuid4().hex[:10]
    factory_id, role_id, user_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    capa_id, analysis_id = uuid.uuid4(), uuid.uuid4()
    product_line_code = f"GL{suffix[:8]}"
    cp_document_no = f"CP-SCOPE-{suffix}"

    async with sessionmaker() as seed:
        seed.add(Factory(id=factory_id, code=f"S{suffix}", name="Scope lock factory"))
        seed.add(RoleDefinition(
            id=role_id, role_key=f"scope_lock_{suffix}", name_zh="候选锁",
            name_en="Scope lock", is_system=False, is_editable=True, is_active=True,
        ))
        await seed.flush()
        seed.add(User(
            user_id=user_id, username=f"scope_lock_{suffix}",
            display_name="Scope lock", email=f"scope-{suffix}@example.com",
            password_hash="test", role_id=role_id, legacy_role="quality_engineer",
            is_active=True, factory_id=factory_id,
        ))
        seed.add(ProductLine(
            code=product_line_code, name="Scope lock line", factory_id=factory_id,
        ))
        await seed.flush()
        from app.models.factory import UserFactory
        from app.models.role import RolePermission, UserProductLine
        seed.add_all([
            RolePermission(role_id=role_id, module='capa', permission_level=3),
            UserFactory(user_id=user_id, factory_id=factory_id),
            UserProductLine(user_id=user_id, product_line_code=product_line_code),
        ])
        await seed.flush()
        capa = CAPAEightD(
            report_id=capa_id, document_no=f"CAPA-SCOPE-{suffix}", title="scope lock",
            product_line_code=product_line_code, factory_id=factory_id,
            status="D8_GATE_PENDING", severity="serious", created_by=user_id,
            created_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
        seed.add(capa)
        await seed.flush()
        seed.add(CapaDocgAnalysis(
            analysis_id=analysis_id, capa_id=capa_id, factory_id=factory_id,
            is_current=True, status="done", affected_docs=[],
            analysis_input_hash=_compute_input_hash(capa, []), llm_available=True,
            completed_at=datetime.now(timezone.utc), generated_by=user_id,
        ))
        await seed.flush()
        seed.add(CapaDocgDecision(
            analysis_id=analysis_id, revision=0, factory_id=factory_id,
            decision="passed", no_affected_confirmed=True, version_snapshot=[],
            decided_by=user_id,
        ))
        await seed.commit()

    gate_blocker = []
    gate_checked = asyncio.Event()
    allow_transition_commit = asyncio.Event()
    writer_reached_scope_lock = asyncio.Event()
    original_gate = capa_service._d8_doc_gate_gate
    real_scope_lock = getattr(product_line_service, "lock_candidate_scopes", None)

    async def _pause_after_gate(db, capa, **kwargs):
        await original_gate(db, capa, **kwargs)
        gate_blocker.append(await db.scalar(text("SELECT pg_backend_pid()")))
        gate_checked.set()
        await allow_transition_commit.wait()

    async def _observe_writer_scope_lock(db, scopes):
        writer_reached_scope_lock.set()
        if real_scope_lock is not None:
            await real_scope_lock(db, scopes)

    monkeypatch.setattr(capa_service, "_d8_doc_gate_gate", _pause_after_gate)
    monkeypatch.setattr(
        control_plan_service, "lock_candidate_scopes",
        _observe_writer_scope_lock, raising=False,
    )
    gate_task = writer_task = None
    try:
        async def _advance():
            async with sessionmaker() as gate_session:
                gate_capa = await gate_session.get(CAPAEightD, capa_id)
                return await capa_service.advance_capa(
                    gate_session, gate_capa, user_id,
                    AdvanceRequest(target_state="D8_APPROVAL_PENDING"),
                )

        async def _create_matching_cp():
            async with sessionmaker() as writer:
                return await control_plan_service.create_control_plan(
                    writer,
                    ControlPlanCreate(
                        title="concurrent candidate", document_no=cp_document_no,
                        product_line_code=product_line_code,
                    ),
                    user_id,
                    factory_id=factory_id,
                )

        gate_task = asyncio.create_task(_advance())
        await asyncio.wait_for(gate_checked.wait(), timeout=2)
        writer_task = asyncio.create_task(_create_matching_cp())
        await asyncio.wait_for(writer_reached_scope_lock.wait(), timeout=2)
        await assert_lock_wait(sessionmaker, writer_task, gate_blocker[0])

        allow_transition_commit.set()
        advanced = await asyncio.wait_for(gate_task, timeout=2)
        created = await asyncio.wait_for(writer_task, timeout=2)
        assert advanced.status == "D8_APPROVAL_PENDING"
        assert created.document_no == cp_document_no
    finally:
        allow_transition_commit.set()
        for task in (gate_task, writer_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (gate_task, writer_task) if task is not None),
            return_exceptions=True,
        )
        async with sessionmaker() as cleanup:
            # LOCAL teardown privilege applies only to fixture-owned rows below.
            await cleanup.execute(text("SET LOCAL session_replication_role = replica"))
            for statement in (
                "DELETE FROM audit_logs WHERE operated_by=:uid",
                "DELETE FROM control_plans WHERE document_no=:cpdoc",
                "DELETE FROM capa_docg_decision WHERE analysis_id=:aid",
                "DELETE FROM capa_docg_analysis WHERE analysis_id=:aid",
                "DELETE FROM capa_r6_material_versions WHERE report_id=:cid",
                "DELETE FROM capa_eightd WHERE report_id=:cid",
                "DELETE FROM user_product_lines WHERE user_id=:uid",
                "DELETE FROM user_factories WHERE user_id=:uid",
                "DELETE FROM role_permissions WHERE role_id=:rid",
                "DELETE FROM product_lines WHERE code=:plcode",
                "DELETE FROM users WHERE user_id=:uid",
                "DELETE FROM role_definitions WHERE id=:rid",
                "DELETE FROM factories WHERE id=:fid",
            ):
                await cleanup.execute(text(statement), {
                    "uid": user_id, "cpdoc": cp_document_no, "aid": analysis_id,
                    "cid": capa_id, "plcode": product_line_code,
                    "rid": role_id, "fid": factory_id,
                })
            await cleanup.commit()


@pytest.mark.asyncio
async def test_control_plan_move_into_candidate_scope_waits_for_scope_lock(
    sessionmaker, monkeypatch,
):
    """Moving a CP into a locked candidate scope waits before its CP row lock."""
    from app.models.control_plan import ControlPlan
    from app.models.factory import Factory
    from app.models.product_line import ProductLine
    from app.models.role import RoleDefinition
    from app.models.user import User
    from app.schemas.control_plan import ControlPlanUpdate
    from app.services import control_plan_service, product_line_service

    suffix = uuid.uuid4().hex[:10]
    factory_id, role_id, user_id, cp_id = (
        uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    )
    old_scope = f"OLD{suffix[:7]}"
    candidate_scope = f"NEW{suffix[:7]}"

    async with sessionmaker() as seed:
        seed.add(Factory(id=factory_id, code=f"M{suffix}", name="Move lock factory"))
        seed.add(RoleDefinition(
            id=role_id, role_key=f"move_lock_{suffix}", name_zh="调入锁",
            name_en="Move lock", is_system=False, is_editable=True, is_active=True,
        ))
        await seed.flush()
        seed.add(User(
            user_id=user_id, username=f"move_lock_{suffix}", display_name="Move lock",
            email=f"move-{suffix}@example.com", password_hash="test", role_id=role_id,
            legacy_role="quality_engineer", is_active=True, factory_id=factory_id,
        ))
        seed.add_all([
            ProductLine(code=old_scope, name="Old scope", factory_id=factory_id),
            ProductLine(code=candidate_scope, name="Candidate scope", factory_id=factory_id),
        ])
        await seed.flush()
        seed.add(ControlPlan(
            cp_id=cp_id, document_no=f"CP-MOVE-{suffix}", title="move scope",
            product_line_code=old_scope, factory_id=factory_id, status="draft",
            created_by=user_id, updated_by=user_id,
        ))
        await seed.commit()

    writer_reached_scope_lock = asyncio.Event()
    real_scope_lock = product_line_service.lock_candidate_scopes

    async def _observe_writer_scope_lock(db, scopes):
        writer_reached_scope_lock.set()
        await real_scope_lock(db, scopes)

    monkeypatch.setattr(
        control_plan_service, "lock_candidate_scopes",
        _observe_writer_scope_lock, raising=False,
    )
    writer_task = None
    try:
        async with sessionmaker() as gate_session:
            await real_scope_lock(
                gate_session, [(factory_id, candidate_scope)]
            )

            async def _move_into_scope():
                async with sessionmaker() as writer:
                    cp = await writer.get(ControlPlan, cp_id)
                    return await control_plan_service.update_control_plan(
                        writer, cp,
                        ControlPlanUpdate(product_line_code=candidate_scope),
                        user_id,
                    )

            writer_task = asyncio.create_task(_move_into_scope())
            await asyncio.wait_for(writer_reached_scope_lock.wait(), timeout=2)
            await assert_lock_wait(
                sessionmaker, writer_task,
                await gate_session.scalar(text("SELECT pg_backend_pid()")),
            )
            await gate_session.commit()

        updated = await asyncio.wait_for(writer_task, timeout=2)
        assert updated.product_line_code == candidate_scope
    finally:
        if writer_task is not None and not writer_task.done():
            writer_task.cancel()
            await asyncio.gather(writer_task, return_exceptions=True)
        async with sessionmaker() as cleanup:
            # LOCAL teardown privilege applies only to fixture-owned rows below.
            await cleanup.execute(text("SET LOCAL session_replication_role = replica"))
            for statement in (
                "DELETE FROM audit_logs WHERE operated_by=:uid",
                "DELETE FROM control_plans WHERE cp_id=:cpid",
                "DELETE FROM product_lines WHERE code IN (:oldscope, :newscope)",
                "DELETE FROM users WHERE user_id=:uid",
                "DELETE FROM role_definitions WHERE id=:rid",
                "DELETE FROM factories WHERE id=:fid",
            ):
                await cleanup.execute(text(statement), {
                    "uid": user_id, "cpid": cp_id, "oldscope": old_scope,
                    "newscope": candidate_scope, "rid": role_id, "fid": factory_id,
                })
            await cleanup.commit()


@pytest.mark.asyncio
async def test_candidate_set_mutators_share_old_and_new_scope_locks(
    db, default_factory, admin_user, monkeypatch,
):
    """CP delete and FMEA create/move/delete all serialize candidate membership."""
    from app.models.control_plan import ControlPlan
    from app.models.product_line import ProductLine
    from app.services import control_plan_service, fmea_service

    suffix = uuid.uuid4().hex[:10]
    old_scope = "DC-DC-100"
    new_scope = f"FM{suffix[:8]}"
    db.add(ProductLine(
        code=new_scope, name="FMEA moved scope", factory_id=default_factory.id,
    ))
    cp = ControlPlan(
        cp_id=uuid.uuid4(), document_no=f"CP-DELETE-{suffix}", title="delete scope",
        product_line_code=old_scope, factory_id=default_factory.id, status="draft",
        created_by=admin_user.user_id, updated_by=admin_user.user_id,
    )
    db.add(cp)
    await db.flush()

    calls: list[tuple[tuple[uuid.UUID, str], ...]] = []

    async def _record_scope_lock(_db, scopes):
        calls.append(tuple(
            (uuid.UUID(str(factory_id)), product_line_code)
            for factory_id, product_line_code in scopes
        ))

    monkeypatch.setattr(
        control_plan_service, "lock_candidate_scopes", _record_scope_lock,
    )
    monkeypatch.setattr(
        fmea_service, "lock_candidate_scopes", _record_scope_lock, raising=False,
    )

    await control_plan_service.delete_control_plan(db, cp, admin_user.user_id)
    fmea = await fmea_service.create_fmea(
        db, "scope fmea", f"PFMEA-SCOPE-{suffix}", "PFMEA",
        admin_user.user_id, product_line_code=old_scope,
        factory_id=default_factory.id,
    )
    await fmea_service.update_fmea(
        db, fmea, title=None, graph_data=None, user_id=admin_user.user_id,
        product_line_code=new_scope,
    )
    await fmea_service.delete_fmea(db, fmea.fmea_id, admin_user.user_id)

    assert calls == [
        ((default_factory.id, old_scope),),
        ((default_factory.id, old_scope),),
        ((default_factory.id, old_scope), (default_factory.id, new_scope)),
        ((default_factory.id, new_scope),),
    ]


@pytest.mark.asyncio
async def test_candidate_scope_lock_fails_closed_without_factory():
    from app.services.product_line_service import lock_candidate_scopes

    with pytest.raises(ValueError, match="Invalid candidate scope"):
        await lock_candidate_scopes(None, [(None, "DC-DC-100")])


@pytest.mark.asyncio
async def test_record_gate_waiver_rejects_no_bump(db, capa_with_done_analysis_no_bump):
    """Ordinary pending_update (FMEA no bump) cannot be waived with fabricated items."""
    from app.services import capa_doc_gate_service
    capa, user = capa_with_done_analysis_no_bump
    await capa_doc_gate_service.run_audit(db, capa, user.user_id)
    with pytest.raises(ValueError, match="无 blocked_modify|不在 blocked audit"):
        await capa_doc_gate_service.record_gate_waiver(
            db, capa, "bypass attempt",
            [{"doc_type": "control_plan", "doc_id": str(uuid.uuid4()),
              "target_key": "x", "field": "control_method"}],
            user.user_id,
        )


@pytest.mark.asyncio
async def test_record_gate_waiver_requires_reason(db, capa_with_cp_blocked_modify):
    from app.services import capa_doc_gate_service
    capa, user, cp, tk, field = capa_with_cp_blocked_modify
    await capa_doc_gate_service.run_audit(db, capa, user.user_id)
    with pytest.raises(ValueError, match="waiver reason 必填"):
        await capa_doc_gate_service.record_gate_waiver(
            db, capa, "  ",
            [{"doc_type": "control_plan", "doc_id": str(cp.cp_id),
              "target_key": tk, "field": field}],
            user.user_id,
        )


@pytest.mark.asyncio
async def test_record_gate_waiver_requires_analysis(db, capa_d8_gate):
    """No current analysis → raise (cannot waive a non-existent gate)."""
    from app.services import capa_doc_gate_service
    capa, user = capa_d8_gate
    with pytest.raises(ValueError, match="未生成影响分析"):
        await capa_doc_gate_service.record_gate_waiver(
            db, capa, "r",
            [{"doc_type": "control_plan", "doc_id": str(uuid.uuid4()),
              "target_key": "x", "field": "control_method"}],
            user.user_id,
        )


@pytest.mark.asyncio
async def test_gate_rejects_malformed_persisted_waiver_item(
    db, capa_with_cp_blocked_modify,
):
    """Persisted malformed waiver items must fail closed, never be skipped."""
    from app.services import capa_service

    capa, user, cp, tk, field = capa_with_cp_blocked_modify
    await capa_doc_gate_service.run_audit(db, capa, user.user_id)
    await capa_doc_gate_service.record_gate_waiver(
        db, capa, "accepted",
        [{"doc_type": "control_plan", "doc_id": str(cp.cp_id),
          "target_key": tk, "field": field}],
        user.user_id,
    )
    decision = (await db.execute(
        select(CapaDocgDecision)
        .where(CapaDocgDecision.analysis_id == select(CapaDocgAnalysis.analysis_id)
               .where(CapaDocgAnalysis.capa_id == capa.report_id)
               .scalar_subquery())
        .order_by(CapaDocgDecision.revision.desc())
    )).scalars().first()
    decision.waiver_items = [{}]
    await db.flush()

    with pytest.raises(ValueError, match="waiver_items 非法"):
        await capa_service._d8_doc_gate_gate(db, capa)


@pytest.mark.asyncio
async def test_gate_rejects_persisted_waiver_item_from_other_audit_run(
    db, capa_with_cp_blocked_modify,
):
    """Every persisted waiver item must bind to the decision's exact audit run."""
    from app.services import capa_service

    capa, user, cp, tk, field = capa_with_cp_blocked_modify
    await capa_doc_gate_service.run_audit(db, capa, user.user_id)
    await capa_doc_gate_service.record_gate_waiver(
        db, capa, "accepted",
        [{"doc_type": "control_plan", "doc_id": str(cp.cp_id),
          "target_key": tk, "field": field}],
        user.user_id,
    )
    decision = (await db.execute(
        select(CapaDocgDecision)
        .where(CapaDocgDecision.analysis_id == select(CapaDocgAnalysis.analysis_id)
               .where(CapaDocgAnalysis.capa_id == capa.report_id)
               .scalar_subquery())
        .order_by(CapaDocgDecision.revision.desc())
    )).scalars().first()
    tampered = dict(decision.waiver_items[0])
    tampered["audit_run_id"] = str(uuid.uuid4())
    decision.waiver_items = [tampered]
    await db.flush()

    with pytest.raises(ValueError, match="waiver_items 非法"):
        await capa_service._d8_doc_gate_gate(db, capa)


@pytest.mark.asyncio
async def test_gate_rejects_persisted_waiver_with_missing_audit_batch(
    db, capa_with_cp_blocked_modify,
):
    """A passed waiver cannot survive deletion of its supporting audit batch."""
    from app.models.capa_doc_gate import CapaDocgAudit
    from app.services import capa_service

    capa, user, cp, tk, field = capa_with_cp_blocked_modify
    await capa_doc_gate_service.run_audit(db, capa, user.user_id)
    await capa_doc_gate_service.record_gate_waiver(
        db, capa, "accepted",
        [{"doc_type": "control_plan", "doc_id": str(cp.cp_id),
          "target_key": tk, "field": field}],
        user.user_id,
    )
    decision = (await db.execute(
        select(CapaDocgDecision)
        .where(CapaDocgDecision.analysis_id == select(CapaDocgAnalysis.analysis_id)
               .where(CapaDocgAnalysis.capa_id == capa.report_id)
               .scalar_subquery())
        .order_by(CapaDocgDecision.revision.desc())
    )).scalars().first()
    audits = (await db.execute(
        select(CapaDocgAudit).where(
            CapaDocgAudit.analysis_id == decision.analysis_id,
            CapaDocgAudit.audit_run_id == decision.audit_run_id,
        )
    )).scalars().all()
    for audit in audits:
        await db.delete(audit)
    await db.flush()

    with pytest.raises(ValueError, match="waiver audit 不完整"):
        await capa_service._d8_doc_gate_gate(db, capa)


@pytest.mark.asyncio
async def test_preflight_exact_waiver_suppresses_only_matched_key(
    db, capa_with_cp_blocked_modify,
):
    """Preflight consumes only exact (doc, target_key, field) from LATEST waiver."""
    from app.services import capa_doc_gate_service
    from app.services.capa_doc_gate_preflight import scan_tenant_breaks
    capa, user, cp, tk, field = capa_with_cp_blocked_modify
    await capa_doc_gate_service.run_audit(db, capa, user.user_id)
    # Before waiver: break reported
    breaks = await scan_tenant_breaks(db, "public")
    assert any(
        b["kind"] == "blocked_modify"
        and b["blocked_modify_target_key"] == tk
        and b["cp_id"] == str(cp.cp_id)
        for b in breaks
    )
    await capa_doc_gate_service.record_gate_waiver(
        db, capa, "accepted",
        [{"doc_type": "control_plan", "doc_id": str(cp.cp_id),
          "target_key": tk, "field": field}],
        user.user_id,
    )
    breaks2 = await scan_tenant_breaks(db, "public")
    assert not any(
        b["kind"] == "blocked_modify"
        and b["blocked_modify_target_key"] == tk
        and b["cp_id"] == str(cp.cp_id)
        for b in breaks2
    )


@pytest.mark.asyncio
async def test_partial_waiver_rejects_residual_keypoint(db, capa_with_cp_blocked_modify):
    """Waiving 1 of 2 blocked_modify keypoints in the same batch must fail."""
    from app.models.capa_doc_gate import CapaDocgAnalysis
    from app.services import capa_doc_gate_service
    from app.services.version_service import compute_pg_jsonb_hash
    from app.models.control_plan_version import ControlPlanVersion

    capa, user, cp, tk, field = capa_with_cp_blocked_modify
    # Expand analysis to two modify keypoints; re-seed latest still missing both.
    analysis = (await db.execute(
        select(CapaDocgAnalysis).where(
            CapaDocgAnalysis.capa_id == capa.report_id,
            CapaDocgAnalysis.is_current == True,  # noqa: E712
        )
    )).scalar_one()
    docs = list(analysis.affected_docs or [])
    docs[0] = dict(docs[0])
    docs[0]["key_points"] = [
        {"target_kind": "cp_item", "expected_action": "modify",
         "field": field, "target_key": tk},
        {"target_kind": "cp_item", "expected_action": "modify",
         "field": field, "target_key": "old-item-b"},
    ]
    analysis.affected_docs = docs
    # Ensure baseline has old-item-b so audit treats it as uncovered modify
    # (latest already only has new-item). Add old-item-b only to baseline snapshot
    # by inserting a new baseline-looking version? Simpler: the coverage loop uses
    # key_points from analysis regardless of baseline membership — uncovered if
    # not matched in diff. For modify, match requires item in modified_items;
    # absent from both sides → not covered. Good.
    await db.flush()

    await capa_doc_gate_service.run_audit(db, capa, user.user_id)
    with pytest.raises(ValueError, match="局部豁免被拒绝|未列入 items"):
        await capa_doc_gate_service.record_gate_waiver(
            db, capa, "only one",
            [{"doc_type": "control_plan", "doc_id": str(cp.cp_id),
              "target_key": tk, "field": field}],
            user.user_id,
        )


@pytest.mark.asyncio
async def test_waiver_rejects_when_fmea_residual_present(db, capa_with_cp_blocked_modify):
    """CP blocked_modify waiver cannot pass a batch that also has FMEA residual."""
    from datetime import timedelta
    from app.models.capa_doc_gate import CapaDocgAnalysis
    from app.models.fmea import FMEADocument
    from app.models.fmea_version import FMEAVersion
    from app.services import capa_doc_gate_service

    capa, user, cp, tk, field = capa_with_cp_blocked_modify
    # Attach a same-factory FMEA with baseline only (no post-capa bump).
    snapshot = {"nodes": [{"id": "node-1", "type": "ProcessStep", "name": "step1"}], "edges": []}
    fmea = FMEADocument(
        fmea_id=uuid.uuid4(), document_no=f"PFMEA-WAIV-{uuid.uuid4().hex[:6]}",
        title="waiver residual FMEA", fmea_type="PFMEA",
        product_line_code=capa.product_line_code, factory_id=capa.factory_id,
        status="approved", graph_data=snapshot, created_by=user.user_id,
    )
    db.add(fmea)
    await db.flush()
    import hashlib
    import json as _json
    bsha = hashlib.sha256(
        _json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    bver = FMEAVersion(
        version_id=uuid.uuid4(), fmea_id=fmea.fmea_id, factory_id=capa.factory_id,
        major_no=1, minor_no=0, snapshot=snapshot, sha256_hash=bsha,
        change_type="approve", change_summary="initial", created_by=user.user_id,
        created_at=capa.created_at - timedelta(days=2),
    )
    db.add(bver)
    await db.flush()

    analysis = (await db.execute(
        select(CapaDocgAnalysis).where(
            CapaDocgAnalysis.capa_id == capa.report_id,
            CapaDocgAnalysis.is_current == True,  # noqa: E712
        )
    )).scalar_one()
    fmea_doc = {
        "doc_type": "fmea", "doc_id": str(fmea.fmea_id), "doc_name": fmea.document_no,
        "baseline_version_id": str(bver.version_id),
        "baseline_version": {"major": 1, "minor": 0, "sha256": bsha},
        "key_points": [{"target_kind": "fmea_node", "expected_action": "modify",
                        "field": "prevention_control", "target_key": "node-1"}],
        "update_suggestion": "更新预防控制",
    }
    analysis.affected_docs = list(analysis.affected_docs or []) + [fmea_doc]
    # Adding the FMEA changed the allowlist -> recompute input hash so run_audit
    # does not reject with "分析输入已变更".
    from app.services.capa_doc_gate_service import _build_allowlist, _compute_input_hash
    analysis.analysis_input_hash = _compute_input_hash(capa, await _build_allowlist(db, capa))
    await db.flush()

    await capa_doc_gate_service.run_audit(db, capa, user.user_id)
    with pytest.raises(ValueError, match="不可豁免的阻塞项"):
        await capa_doc_gate_service.record_gate_waiver(
            db, capa, "try partial",
            [{"doc_type": "control_plan", "doc_id": str(cp.cp_id),
              "target_key": tk, "field": field}],
            user.user_id,
        )


@pytest.mark.asyncio
async def test_waiver_version_bump_invalidates_gate(db, capa_with_cp_blocked_modify):
    """After structured waiver, a new CP version must fail C8 / version binding."""
    from app.models.control_plan_version import ControlPlanVersion
    from app.services import capa_doc_gate_service, capa_service
    from app.services.version_service import compute_pg_jsonb_hash

    capa, user, cp, tk, field = capa_with_cp_blocked_modify
    await capa_doc_gate_service.run_audit(db, capa, user.user_id)
    await capa_doc_gate_service.record_gate_waiver(
        db, capa, "accepted",
        [{"doc_type": "control_plan", "doc_id": str(cp.cp_id),
          "target_key": tk, "field": field}],
        user.user_id,
    )
    # Gate passes at the bound version
    await capa_service._d8_doc_gate_gate(db, capa)

    # Author a newer CP version that still lacks the waived target_key
    items = [{"item_id": "new-item-2", "source_fmea_node_id": "s1",
              "product_characteristic": "x", "control_method": "m-newer"}]
    header = {}
    sha = await compute_pg_jsonb_hash(db, {"header": header, "items": items})
    db.add(ControlPlanVersion(
        version_id=uuid.uuid4(), cp_id=cp.cp_id, factory_id=capa.factory_id,
        major_no=1, minor_no=2, header_snapshot=header, items_snapshot=items,
        sha256_hash=sha, change_type="minor", change_summary="post-waiver bump",
        created_by=user.user_id, created_at=datetime.now(timezone.utc),
    ))
    await db.flush()

    with pytest.raises(ValueError, match="文档已变更|版本已变更"):
        await capa_service._d8_doc_gate_gate(db, capa)


@pytest.mark.asyncio
async def test_preflight_stale_waiver_version_no_longer_suppresses(
    db, capa_with_cp_blocked_modify,
):
    """Preflight must re-report break when CP version drifts after waiver."""
    from app.models.control_plan_version import ControlPlanVersion
    from app.services import capa_doc_gate_service
    from app.services.capa_doc_gate_preflight import scan_tenant_breaks
    from app.services.version_service import compute_pg_jsonb_hash

    capa, user, cp, tk, field = capa_with_cp_blocked_modify
    await capa_doc_gate_service.run_audit(db, capa, user.user_id)
    await capa_doc_gate_service.record_gate_waiver(
        db, capa, "accepted",
        [{"doc_type": "control_plan", "doc_id": str(cp.cp_id),
          "target_key": tk, "field": field}],
        user.user_id,
    )
    assert not any(
        b["kind"] == "blocked_modify" and b["cp_id"] == str(cp.cp_id)
        for b in await scan_tenant_breaks(db, "public")
    )
    items = [{"item_id": "new-item-2", "source_fmea_node_id": "s1",
              "product_characteristic": "x", "control_method": "m-newer"}]
    header = {}
    sha = await compute_pg_jsonb_hash(db, {"header": header, "items": items})
    db.add(ControlPlanVersion(
        version_id=uuid.uuid4(), cp_id=cp.cp_id, factory_id=capa.factory_id,
        major_no=1, minor_no=2, header_snapshot=header, items_snapshot=items,
        sha256_hash=sha, change_type="minor", change_summary="post-waiver",
        created_by=user.user_id, created_at=datetime.now(timezone.utc),
    ))
    await db.flush()
    breaks = await scan_tenant_breaks(db, "public")
    assert any(
        b["kind"] == "blocked_modify"
        and b["blocked_modify_target_key"] == tk
        and b["cp_id"] == str(cp.cp_id)
        for b in breaks
    )


@pytest.mark.asyncio
async def test_phase2_non_dict_llm_output_becomes_failed(db, capa_d8_gate_with_docs, docg_llm_mock):
    """Top-level non-dict LLM response must mark analysis failed, not leave running."""
    from app.models.capa_doc_gate import CapaDocgAnalysis
    from sqlalchemy import select
    capa, user = capa_d8_gate_with_docs
    docg_llm_mock.return_value = None  # non-dict top-level
    result = await capa_doc_gate_service.generate_impact_analysis(db, capa, user.user_id)
    assert result["status"] == "failed"
    rows = (await db.execute(
        select(CapaDocgAnalysis).where(CapaDocgAnalysis.capa_id == capa.report_id)
    )).scalars().all()
    assert any(r.status == "failed" for r in rows)
    assert not any(r.status == "running" for r in rows)


def test_add_requires_field_and_nonempty_value():
    """add without field fails validation; empty control_method does not cover."""
    from app.services.capa_doc_gate_service import _validate_key_point, _match_key_point
    cand = {
        "doc_type": "control_plan",
        "existing_targets": [],
        "add_anchors": [{"parent_node_id": "node-5", "node_type": "FailureMode"}],
        "baseline_version": {"major": 1, "minor": 0, "sha256": "x"},
    }
    kp_nofield = {
        "expected_action": "add", "target_kind": "cp_item",
        "add_anchor": {"parent_node_id": "node-5", "node_type": "FailureMode",
                       "business_key": "char-a"},
    }
    err = _validate_key_point(kp_nofield, cand)
    assert err is not None and "field" in err

    kp = {**kp_nofield, "field": "control_method"}
    assert _validate_key_point(kp, cand) is None

    # empty control_method on added item → not covered
    diff_empty = {
        "items": {
            "added_items": [{
                "item_id": "i1", "source_fmea_node_id": "node-5",
                "product_characteristic": "char-a", "control_method": "",
            }],
            "deleted_items": [], "modified_items": [],
        }
    }
    assert _match_key_point(kp, diff_empty, latest=None, doc_type="control_plan") is False
    # non-empty → covered
    diff_ok = {
        "items": {
            "added_items": [{
                "item_id": "i1", "source_fmea_node_id": "node-5",
                "product_characteristic": "char-a", "control_method": "SPC",
            }],
            "deleted_items": [], "modified_items": [],
        }
    }
    assert _match_key_point(kp, diff_ok, latest=None, doc_type="control_plan") is True


def test_discriminant_presence_not_truthiness():
    """Both target_key + add_anchor present: coerce by action, then validate remainder.

    Small models often emit both; validator pops the wrong discriminant rather
    than hard-failing with 互斥. Empty target_key after coerce still fails
    'modify 须 target_key'.
    """
    from app.services.capa_doc_gate_service import _validate_key_point
    cand = {
        "doc_type": "fmea",
        "existing_targets": [{"target_kind": "fmea_node", "target_key": "node-1",
                             "allowed_fields": ["prevention_control"]}],
        "add_anchors": [{"parent_node_id": "node-1", "node_type": "FailureMode",
                         "business_key": "bk"}],
        "baseline_version": {"major": 1, "minor": 0, "sha256": "x"},
    }
    # both keys present with empty target_key → add_anchor dropped, empty key fails
    err = _validate_key_point(
        {"expected_action": "modify", "target_kind": "fmea_node",
         "target_key": "", "add_anchor": {}, "field": "prevention_control"},
        cand,
    )
    assert err is not None and ("target_key" in err or "互斥" in err)
    # both present with valid target_key → coerces cleanly to modify
    kp = {"expected_action": "modify", "target_kind": "fmea_node",
          "target_key": "node-1", "add_anchor": {"parent_node_id": "node-1"},
          "field": "prevention_control"}
    assert _validate_key_point(kp, cand) is None
    assert "add_anchor" not in kp


def test_match_key_point_cp_modify_uses_item_id_and_field():
    """CP modify: target_key is item_id; field must appear in changes."""
    from app.services.capa_doc_gate_service import _match_key_point
    diff = {
        "items": {
            "modified_items": [
                {"item_id": "item-1", "source_fmea_node_id": "node-5",
                 "changes": [{"field": "control_method", "old": "a", "new": "b"}]}
            ],
            "added_items": [],
            "deleted_items": [],
        },
        "headers": [],
    }
    kp = {"expected_action": "modify", "target_kind": "cp_item",
          "field": "control_method", "target_key": "item-1"}
    assert _match_key_point(kp, diff, latest=None, doc_type="control_plan") is True
    kp_wrong = {**kp, "field": "reaction_plan"}
    assert _match_key_point(kp_wrong, diff, latest=None, doc_type="control_plan") is False
    kp_wrong_id = {**kp, "target_key": "item-x"}
    assert _match_key_point(kp_wrong_id, diff, latest=None, doc_type="control_plan") is False


def test_match_key_point_cp_delete_uses_item_id():
    """CP delete: target_key is item_id."""
    from app.services.capa_doc_gate_service import _match_key_point
    diff = {
        "items": {
            "modified_items": [],
            "added_items": [],
            "deleted_items": [{"item_id": "item-1", "source_fmea_node_id": "node-5"}],
        },
        "headers": [],
    }
    kp = {"expected_action": "delete", "target_kind": "cp_item",
          "field": "control_method", "target_key": "item-1"}
    assert _match_key_point(kp, diff, latest=None, doc_type="control_plan") is True
    kp_miss = {**kp, "target_key": "item-x"}
    assert _match_key_point(kp_miss, diff, latest=None, doc_type="control_plan") is False


def test_document_kind_rejects_non_add_and_existing_baseline():
    """document target_kind only valid for baseline=NULL + add (gate bypass fix)."""
    cand_existing = {
        "doc_type": "fmea",
        "existing_targets": [{"target_kind": "fmea_node", "target_key": "node-1",
                             "allowed_fields": ["prevention_control"]}],
        "add_anchors": [],
        "baseline_version": {"major": 1, "minor": 0, "sha256": "x"},
    }
    # document/delete on existing FMEA → reject
    err = _validate_key_point(
        {"expected_action": "delete", "target_kind": "document", "target_key": "any"},
        cand_existing,
    )
    assert err is not None
    # document/add on existing baseline → reject
    err2 = _validate_key_point(
        {"expected_action": "add", "target_kind": "document"},
        cand_existing,
    )
    assert err2 is not None and "baseline" in err2
    # document/add on new FMEA (baseline=None) → ok
    cand_new = {**cand_existing, "baseline_version": None, "existing_targets": []}
    assert _validate_key_point(
        {"expected_action": "add", "target_kind": "document"}, cand_new
    ) is None
    # document/add on new CP (baseline=None) → ok (was wrongly fmea-only)
    cand_cp = {
        "doc_type": "control_plan", "existing_targets": [], "add_anchors": [],
        "baseline_version": None,
    }
    assert _validate_key_point(
        {"expected_action": "add", "target_kind": "document"}, cand_cp
    ) is None


def test_delete_field_must_be_in_allowed_fields():
    """delete with field outside allowed_fields → validation error."""
    cand = {
        "doc_type": "fmea",
        "existing_targets": [{"target_kind": "fmea_node", "target_key": "node-1",
                             "allowed_fields": ["prevention_control", "detection_control"]}],
        "add_anchors": [],
        "baseline_version": {"major": 1, "minor": 0, "sha256": "x"},
    }
    err = _validate_key_point(
        {"expected_action": "delete", "target_kind": "fmea_node",
         "target_key": "node-1", "field": "totally_fake"},
        cand,
    )
    assert err is not None and "field" in err


def test_non_object_llm_output_returns_error_string():
    """Non-dict docs/key_points must not AttributeError.

    Top-level non-dict doc → hard error string. Non-list key_points on a known
    doc → error string (vacuous-pass guard). Non-dict items inside a list are
    dropped; if all are dropped the known doc fails the same guard.
    """
    cand = {
        "doc_type": "fmea", "doc_id": "d1", "doc_name": "F",
        "baseline_version_id": None, "baseline_version": None,
        "existing_targets": [], "add_anchors": [],
    }
    r1 = _validate_and_backfill({"affected_docs": [None]}, [cand])
    assert isinstance(r1, str) and "对象" in r1
    # Non-list key_points on a known doc → error (not silent drop)
    r2 = _validate_and_backfill(
        {"affected_docs": [{"doc_id": "d1", "key_points": "oops", "update_suggestion": "s"}]},
        [cand],
    )
    assert isinstance(r2, str) and "key_points" in r2
    # Known doc with all-non-dict key_point items → vacuous → error (key_points mentioned)
    r3 = _validate_and_backfill(
        {"affected_docs": [{"doc_id": "d1", "key_points": [None], "update_suggestion": "s"}]},
        [cand],
    )
    assert isinstance(r3, str) and "key_points" in r3


def test_match_document_only_covers_add():
    """Defensive: document/delete must not auto-pass even if it reaches match."""
    assert _match_key_point(
        {"expected_action": "add", "target_kind": "document"}, {}, None, "fmea"
    ) is True
    assert _match_key_point(
        {"expected_action": "delete", "target_kind": "document", "target_key": "x"},
        {}, None, "fmea",
    ) is False


def test_validate_rejects_duplicate_docs_and_delete_unknown_target():
    cand = {
        "doc_type": "fmea", "doc_id": "d1", "doc_name": "F",
        "baseline_version_id": "v1",
        "baseline_version": {"major": 1, "minor": 0, "sha256": "x"},
        "existing_targets": [
            {"target_kind": "fmea_node", "target_key": "node-1",
             "allowed_fields": ["prevention_control"]},
            {"target_kind": "fmea_node", "target_key": "node-2",
             "allowed_fields": ["detection_control"]},
        ],
        "add_anchors": [],
    }
    # delete unknown target_key (multi-target with same allowed field so no unique recovery)
    err = _validate_key_point(
        {"expected_action": "delete", "target_kind": "fmea_node",
         "target_key": "nope", "field": "prevention_control"},
        {
            "doc_type": "fmea", "doc_id": "d1", "doc_name": "F",
            "baseline_version_id": "v1",
            "baseline_version": {"major": 1, "minor": 0, "sha256": "x"},
            "existing_targets": [
                {"target_kind": "fmea_node", "target_key": "node-1",
                 "allowed_fields": ["prevention_control"]},
                {"target_kind": "fmea_node", "target_key": "node-2",
                 "allowed_fields": ["prevention_control"]},
            ],
            "add_anchors": [],
        },
    )
    assert err is not None and ("allowlist" in err or "target_key" in err)
    # delete without field still rejected
    err_nf = _validate_key_point(
        {"expected_action": "delete", "target_kind": "fmea_node", "target_key": "node-1"},
        cand,
    )
    assert err_nf is not None and "field" in err_nf
    # duplicate docs are skipped (not hard-failed) — first wins
    phase2 = {
        "affected_docs": [
            {"doc_id": "d1", "key_points": [
                {"expected_action": "modify", "target_kind": "fmea_node",
                 "field": "prevention_control", "target_key": "node-1"}
            ], "update_suggestion": "s"},
            {"doc_id": "d1", "key_points": [
                {"expected_action": "modify", "target_kind": "fmea_node",
                 "field": "prevention_control", "target_key": "node-1"}
            ], "update_suggestion": "s2"},
        ]
    }
    r = _validate_and_backfill(phase2, [cand])
    # Duplicates are skipped quietly (first wins); not a hard error string.
    assert isinstance(r, list) and len(r) == 1
    assert r[0]["doc_id"] == "d1"


# ---------------------------------------------------------------------------
# P1#5: empty affected_docs from LLM → done (not failed); confirm_no_affected path
# ---------------------------------------------------------------------------


def test_validate_and_backfill_accepts_empty_list():
    """LLM returning [] is a valid done state (spec C4), not a validation error."""
    result = _validate_and_backfill({"affected_docs": []}, candidates=[])
    assert result == []


@pytest.mark.asyncio
async def test_empty_llm_output_produces_done_analysis(db, capa_d8_gate_with_docs, docg_llm_mock):
    """LLM returns affected_docs=[] → analysis done with empty list → confirm_no_affected → passed."""
    capa, user = capa_d8_gate_with_docs
    docg_llm_mock.return_value = {"affected_docs": []}
    result = await capa_doc_gate_service.generate_impact_analysis(db, capa, user.user_id)
    assert result["status"] == "done"
    analysis = await db.scalar(
        select(CapaDocgAnalysis).where(
            CapaDocgAnalysis.capa_id == capa.report_id, CapaDocgAnalysis.is_current.is_(True)
        )
    )
    assert analysis is not None
    assert analysis.status == "done"
    assert analysis.affected_docs == []
    # confirm_no_affected now reachable
    conf = await capa_doc_gate_service.confirm_no_affected(db, capa, user.user_id, "核对现行文件已覆盖")
    assert conf["decision"] == "passed"
    assert conf["no_affected_confirmed"] is True
    decision = (await db.execute(
        select(CapaDocgDecision).where(CapaDocgDecision.analysis_id == analysis.analysis_id)
    )).scalar_one()
    assert decision.decision == "passed"
    assert decision.no_affected_confirmed is True


# ---------------------------------------------------------------------------
# P0#2 end-to-end: wrong-field bump → audit incomplete (not passed)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wrong_field_bump_does_not_pass_audit(db, capa_d8_gate_with_docs):
    """Analysis requires prevention_control change; bump only changes description → incomplete/blocked."""
    from app.models.fmea import FMEADocument
    from app.services.version_service import get_latest_fmea_version
    from tests.capa.conftest import _make_done_analysis

    capa, user = capa_d8_gate_with_docs
    fmea = await db.get(FMEADocument, capa.fmea_ref_id)
    baseline_ver = await get_latest_fmea_version(db, fmea.fmea_id)
    baseline_version = {"major": baseline_ver.major_no, "minor": baseline_ver.minor_no, "sha256": baseline_ver.sha256_hash}

    # Bump that only changes description (NOT prevention_control)
    wrong_snap = {
        "nodes": [{"id": "node-1", "type": "ProcessStep", "name": "step1", "description": "changed-desc"}],
        "edges": [],
    }
    fmea.graph_data = wrong_snap
    await db.execute(text(
        "INSERT INTO fmea_versions (version_id, fmea_id, factory_id, major_no, minor_no, "
        "snapshot, sha256_hash, change_summary, change_type, created_by, created_at) "
        "VALUES (:vid, :fid, :fact, 1, 1, CAST(:snap AS JSONB), "
        "encode(digest(CAST(:snap AS JSONB)::text, 'sha256'), 'hex'), "
        "'wrong-field', 'minor', :uid, NOW())"
    ), {
        "vid": uuid.uuid4(), "fid": fmea.fmea_id, "fact": capa.factory_id,
        "snap": json.dumps(wrong_snap), "uid": user.user_id,
    })
    await db.flush()

    affected = [{
        "doc_type": "fmea", "doc_id": str(capa.fmea_ref_id), "doc_name": "DocGate FMEA",
        "baseline_version_id": str(baseline_ver.version_id), "baseline_version": baseline_version,
        "key_points": [{"target_kind": "fmea_node", "expected_action": "modify",
                        "field": "prevention_control", "target_key": "node-1"}],
        "update_suggestion": "更新预防控制",
    }]
    await _make_done_analysis(db, capa, user, affected)

    result = await capa_doc_gate_service.run_audit(db, capa, user.user_id)
    assert result["decision"] == "blocked"
    # Coverage for the key_point is False (wrong field)
    assert any(
        a["status"] == "incomplete" and a["covered_count"] == 0
        for a in result["audits"]
    )


def test_validate_remaps_item_id_used_as_doc_id():
    """Small models sometimes put CP item_id in doc_id; remap to parent CP doc_id.

    Regression US-E2E-01.7: LLM returned DOCGATE item UUID as doc_id →
    'LLM 输出非法 doc_id' even though item belongs to an allowlisted CP.
    """
    item_id = "a0000007-0001-4000-8000-000000000002"
    cp_id = "a0000007-0001-4000-8000-000000000001"
    cand = {
        "doc_type": "control_plan",
        "doc_id": cp_id,
        "doc_name": "CP-E2E-DOCGATE-001",
        "baseline_version_id": "v1",
        "baseline_version": {"major": 1, "minor": 0, "sha256": "x"},
        "existing_targets": [
            {
                "target_kind": "cp_item",
                "target_key": item_id,
                "allowed_fields": ["control_method"],
            }
        ],
        "add_anchors": [],
    }
    phase2 = {
        "affected_docs": [
            {
                "doc_id": item_id,  # wrong: item_id used as doc_id
                "update_suggestion": "更新控制方法",
                "key_points": [
                    {
                        "expected_action": "modify",
                        "target_kind": "cp_item",
                        "field": "control_method",
                        "target_key": item_id,
                    }
                ],
            }
        ]
    }
    r = _validate_and_backfill(phase2, [cand])
    assert isinstance(r, list) and len(r) == 1
    assert r[0]["doc_id"] == cp_id
    assert r[0]["doc_type"] == "control_plan"


def test_validate_skips_unknown_doc_id():
    """Unknown doc_ids are dropped; allowlisted docs still pass (small-model noise)."""
    cand = {
        "doc_type": "fmea",
        "doc_id": "d1",
        "doc_name": "F",
        "baseline_version_id": None,
        "baseline_version": None,
        "existing_targets": [],
        "add_anchors": [],
    }
    # only unknown → empty list (valid C4 done state)
    r = _validate_and_backfill(
        {
            "affected_docs": [
                {
                    "doc_id": "totally-unknown",
                    "update_suggestion": "s",
                    "key_points": [
                        {
                            "expected_action": "add",
                            "target_kind": "document",
                        }
                    ],
                }
            ]
        },
        [cand],
    )
    assert r == []
    # unknown + known → keep known only
    r2 = _validate_and_backfill(
        {
            "affected_docs": [
                {
                    "doc_id": "totally-unknown",
                    "update_suggestion": "s",
                    "key_points": [
                        {"expected_action": "add", "target_kind": "document"}
                    ],
                },
                {
                    "doc_id": "d1",
                    "update_suggestion": "更新 FMEA",
                    "key_points": [
                        {"expected_action": "add", "target_kind": "document"}
                    ],
                },
            ]
        },
        [cand],
    )
    assert isinstance(r2, list) and len(r2) == 1 and r2[0]["doc_id"] == "d1"


def test_validate_coerces_control_plan_item_node_type():
    """LLM may invent node_type=ControlPlanItem for CP adds; coerce to allowlisted type.

    US-E2E-01.7 live: after doc_id remap, validation failed on
    '非法 node_type: ControlPlanItem'. CP add_anchors use FailureMode.
    """
    parent = "fm-seed-1"
    cand = {
        "doc_type": "control_plan",
        "doc_id": "cp1",
        "doc_name": "CP",
        "baseline_version_id": "v1",
        "baseline_version": {"major": 1, "minor": 0, "sha256": "x"},
        "existing_targets": [],
        "add_anchors": [{"parent_node_id": parent, "node_type": "FailureMode"}],
    }
    phase2 = {
        "affected_docs": [
            {
                "doc_id": "cp1",
                "update_suggestion": "新增控制项",
                "key_points": [
                    {
                        "expected_action": "add",
                        "target_kind": "cp_item",
                        "field": "control_method",
                        "add_anchor": {
                            "parent_node_id": parent,
                            "node_type": "ControlPlanItem",
                            "business_key": "孔径",
                        },
                    }
                ],
            }
        ]
    }
    r = _validate_and_backfill(phase2, [cand])
    assert isinstance(r, list) and len(r) == 1
    kp = r[0]["key_points"][0]
    assert kp["add_anchor"]["node_type"] == "FailureMode"


def test_validate_fills_empty_update_suggestion():
    """Small models often omit update_suggestion; fill a deterministic default."""
    cand = {
        "doc_type": "fmea",
        "doc_id": "d1",
        "doc_name": "F",
        "baseline_version_id": "v1",
        "baseline_version": {"major": 1, "minor": 0, "sha256": "x"},
        "existing_targets": [
            {
                "target_kind": "fmea_node",
                "target_key": "node-1",
                "allowed_fields": ["name"],
            }
        ],
        "add_anchors": [],
    }
    phase2 = {
        "affected_docs": [
            {
                "doc_id": "d1",
                "update_suggestion": "   ",
                "key_points": [
                    {
                        "expected_action": "modify",
                        "target_kind": "fmea_node",
                        "field": "name",
                        "target_key": "node-1",
                    }
                ],
            }
        ]
    }
    r = _validate_and_backfill(phase2, [cand])
    assert isinstance(r, list) and len(r) == 1
    assert r[0]["update_suggestion"].strip()


def test_validate_coerces_target_key_add_anchor_mutex():
    """LLM sometimes emits both target_key and add_anchor; keep action-appropriate one."""
    parent = "fm-1"
    item = "item-1"
    cand = {
        "doc_type": "control_plan",
        "doc_id": "cp1",
        "doc_name": "CP",
        "baseline_version_id": "v1",
        "baseline_version": {"major": 1, "minor": 0, "sha256": "x"},
        "existing_targets": [
            {
                "target_kind": "cp_item",
                "target_key": item,
                "allowed_fields": ["control_method"],
            }
        ],
        "add_anchors": [{"parent_node_id": parent, "node_type": "FailureMode"}],
    }
    phase2 = {
        "affected_docs": [
            {
                "doc_id": "cp1",
                "update_suggestion": "改",
                "key_points": [
                    {
                        "expected_action": "modify",
                        "target_kind": "cp_item",
                        "field": "control_method",
                        "target_key": item,
                        "add_anchor": {
                            "parent_node_id": parent,
                            "node_type": "FailureMode",
                            "business_key": "x",
                        },
                    }
                ],
            }
        ]
    }
    r = _validate_and_backfill(phase2, [cand])
    assert isinstance(r, list), r
    kp = r[0]["key_points"][0]
    assert "target_key" in kp and "add_anchor" not in kp


def test_validate_strips_fields_suffix_from_target_key():
    """LLM may echo prompt rendering: target_key=uuid(fields=[...])."""
    item = "a0000007-0001-4000-8000-000000000002"
    cand = {
        "doc_type": "control_plan",
        "doc_id": "cp1",
        "doc_name": "CP",
        "baseline_version_id": "v1",
        "baseline_version": {"major": 1, "minor": 0, "sha256": "x"},
        "existing_targets": [
            {
                "target_kind": "cp_item",
                "target_key": item,
                "allowed_fields": ["control_method"],
            }
        ],
        "add_anchors": [],
    }
    phase2 = {
        "affected_docs": [
            {
                "doc_id": "cp1",
                "update_suggestion": "改控制方法",
                "key_points": [
                    {
                        "expected_action": "modify",
                        "target_kind": "cp_item",
                        "field": "control_method",
                        "target_key": f"{item}(fields=['control_method'])",
                    }
                ],
            }
        ]
    }
    r = _validate_and_backfill(phase2, [cand])
    assert isinstance(r, list), r
    assert r[0]["key_points"][0]["target_key"] == item


def test_validate_recovers_single_existing_target_key():
    """When LLM invents a garbage target_key but doc has one item, use that item."""
    item = "item-only"
    cand = {
        "doc_type": "control_plan",
        "doc_id": "cp1",
        "doc_name": "CP",
        "baseline_version_id": "v1",
        "baseline_version": {"major": 1, "minor": 0, "sha256": "x"},
        "existing_targets": [
            {
                "target_kind": "cp_item",
                "target_key": item,
                "allowed_fields": ["control_method"],
            }
        ],
        "add_anchors": [],
    }
    phase2 = {
        "affected_docs": [
            {
                "doc_id": "cp1",
                "update_suggestion": "改",
                "key_points": [
                    {
                        "expected_action": "modify",
                        "target_kind": "cp_item",
                        "field": "control_method",
                        "target_key": "fields=['control_method']",
                    }
                ],
            }
        ]
    }
    r = _validate_and_backfill(phase2, [cand])
    assert isinstance(r, list), r
    assert r[0]["key_points"][0]["target_key"] == item
