import copy
import uuid
import pytest
from sqlalchemy import select, select as _sel
from app.models.capa import CAPAEightD, CapaD7NodeAction
from app.models.fmea import FMEADocument
from app.schemas.capa_verification import D7AutoFillRequest, D7NodeActionCreate
from app.services.capa_d7_action_service import (
    ConflictError, auto_fill_d7, list_d7_actions, record_d7_action,
)

pytestmark = pytest.mark.requires_db


async def _make_capa(db, factory_id, user_id, d5="ActionA", status="D7_PREVENTION"):
    capa = CAPAEightD(
        report_id=uuid.uuid4(), document_no=f"8D-D7-{uuid.uuid4().hex[:6]}",
        title="t", product_line_code="DC-DC-100", factory_id=factory_id,
        created_by=user_id, status=status, d5_correction=d5,
    )
    db.add(capa); await db.flush()
    return capa


async def _make_fmea(db, factory_id, user_id, fm_id="fm-1", cause_id="c-1", pl_code="DC-DC-100"):
    graph = {"nodes": [
        {"id": fm_id, "type": "FailureMode", "name": "Cold solder joint"},
        {"id": cause_id, "type": "FailureCause", "name": "Parameter drift"},
    ], "edges": [{"source": cause_id, "target": fm_id, "type": "CAUSE_OF"}]}
    fmea = FMEADocument(
        fmea_id=uuid.uuid4(), document_no=f"PFMEA-D7-{uuid.uuid4().hex[:6]}", title="t",
        fmea_type="PFMEA", product_line_code=pl_code, factory_id=factory_id,
        status="draft", created_by=user_id, graph_data=graph,
    )
    db.add(fmea); await db.flush()
    return fmea


async def _link_capa_fmea(db, capa, fmea, fm_id="fm-1"):
    # R13 backfill: record/auto_fill now require the req key in the current D7 recommendation set --——
    # link the FMEA + point at the FailureMode node so linked matching yields a recommendation with that key.
    capa.fmea_ref_id = fmea.fmea_id
    capa.fmea_node_id = fm_id
    await db.flush()
    return capa


@pytest.mark.asyncio
async def test_record_confirmed_inserts_and_audits(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id)
    await _link_capa_fmea(db, capa, fmea)
    rec = await record_d7_action(db, capa, D7NodeActionCreate(
        action="confirmed", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked"), admin_user)
    assert rec.action == "confirmed"


@pytest.mark.asyncio
async def test_record_action_on_rule_engine_fallback_rec(db, default_factory, admin_user):
    """confirm/skip of rule-engine fallback recommendations (fmea_id=None) can be stored (US-E2E-01 defect 5)."""
    from app.services.capa_service import get_d7_recommendations
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d5="Tighten the bolt dimension tolerance")
    capa.d4_root_cause = "Incoming bolt dimensions out of tolerance"
    await db.flush()
    recs = get_d7_recommendations(
        {"fmea_ref_id": None, "fmea_node_id": None, "d4_root_cause": capa.d4_root_cause,
         "d5_correction": capa.d5_correction, "product_line_code": capa.product_line_code},
        [], allowed_product_lines=[capa.product_line_code],
    )
    assert recs and recs[0]["match_source"] == "rule" and recs[0]["fmea_id"] is None
    fallback = recs[0]
    action = await record_d7_action(db, capa, D7NodeActionCreate(
        action="confirmed", fmea_id=None,
        failure_mode_node_id=fallback["failure_mode_node_id"],
        match_source="rule"), admin_user)
    assert action.action == "confirmed"
    assert action.fmea_id is None
    assert action.failure_mode_node_id == fallback["failure_mode_node_id"]


@pytest.mark.asyncio
async def test_record_idempotent_same_action_and_reason(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id)
    await _link_capa_fmea(db, capa, fmea)
    req = D7NodeActionCreate(action="confirmed", fmea_id=fmea.fmea_id,
                            failure_mode_node_id="fm-1", failure_cause_node_id="c-1",
                            match_source="linked")
    first = await record_d7_action(db, capa, req, admin_user)
    second = await record_d7_action(db, capa, req, admin_user)
    assert second.action_id == first.action_id   # idempotent: returns the existing row, no new row
    all_rows = (await db.execute(
        select(CapaD7NodeAction).where(CapaD7NodeAction.capa_id == capa.report_id)
    )).scalars().all()
    assert len(all_rows) == 1


@pytest.mark.asyncio
async def test_record_d7_action_idempotent_refreshes_hash(db, default_factory, admin_user):
    # an idempotent re-confirm must refresh recommendation_hash so an FMEA node rename does not cause a stale lock.
    from app.services.capa_d7_action_service import _compute_current_d7_recs, _find_rec, _hash_for_rec
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id)
    await _link_capa_fmea(db, capa, fmea)
    req = D7NodeActionCreate(
        action="confirmed", fmea_id=fmea.fmea_id,
        failure_mode_node_id="fm-1", failure_cause_node_id="c-1",
        match_source="linked",
    )
    action = await record_d7_action(db, capa, req, admin_user)
    rec1 = _find_rec(
        await _compute_current_d7_recs(db, capa),
        fmea_id=fmea.fmea_id,
        failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1",
    )
    h1 = _hash_for_rec(rec1)
    assert action.recommendation_hash == h1

    # rename the FailureMode -> current rec hash becomes (H2)
    graph = copy.deepcopy(fmea.graph_data)
    for n in graph["nodes"]:
        if n["id"] == "fm-1":
            n["name"] = "Cold solder joint (renamed)"
    fmea.graph_data = graph
    await db.flush()

    rec2 = _find_rec(
        await _compute_current_d7_recs(db, capa),
        fmea_id=fmea.fmea_id,
        failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1",
    )
    h2 = _hash_for_rec(rec2)
    assert h2 != h1

    # re-confirm with the same action + reason: idempotent branch, hash must refresh to H2
    refreshed = await record_d7_action(db, capa, req, admin_user)
    assert refreshed.action_id == action.action_id
    assert refreshed.recommendation_hash == h2


@pytest.mark.asyncio
async def test_record_change_action_writes_changed_audit(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id)
    await _link_capa_fmea(db, capa, fmea)
    await record_d7_action(db, capa, D7NodeActionCreate(
        action="confirmed", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked"), admin_user)
    rec = await record_d7_action(db, capa, D7NodeActionCreate(
        action="skipped", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked", reason="not_applicable"), admin_user)
    assert rec.action == "skipped"
    assert rec.reason == "not_applicable"


@pytest.mark.asyncio
async def test_record_fmea_not_found_lookup(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    with pytest.raises(LookupError):
        await record_d7_action(db, capa, D7NodeActionCreate(
            action="confirmed", fmea_id=uuid.uuid4(), failure_mode_node_id="fm-1",
            match_source="linked"), admin_user)


@pytest.mark.asyncio
async def test_record_cross_factory_fmea_permission(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    # create the FMEA
    from app.models.factory import Factory
    other = Factory(id=uuid.uuid4(), code="OTHER", name="Other")
    db.add(other); await db.flush()
    fmea = await _make_fmea(db, other.id, admin_user.user_id)
    with pytest.raises(PermissionError):
        await record_d7_action(db, capa, D7NodeActionCreate(
            action="confirmed", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
            match_source="linked"), admin_user)


@pytest.mark.asyncio
async def test_list_d7_actions_filters_by_capa_and_orders_desc(db, default_factory, admin_user):
    capa_a = await _make_capa(db, default_factory.id, admin_user.user_id)
    fmea_a1 = await _make_fmea(db, default_factory.id, admin_user.user_id, fm_id="fm-1", cause_id="c-1")
    await _link_capa_fmea(db, capa_a, fmea_a1)
    await record_d7_action(db, capa_a, D7NodeActionCreate(
        action="confirmed", fmea_id=fmea_a1.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked"), admin_user)
    fmea_a2 = await _make_fmea(db, default_factory.id, admin_user.user_id, fm_id="fm-2", cause_id="c-2")
    await _link_capa_fmea(db, capa_a, fmea_a2, fm_id="fm-2")
    await record_d7_action(db, capa_a, D7NodeActionCreate(
        action="skipped", fmea_id=fmea_a2.fmea_id, failure_mode_node_id="fm-2",
        failure_cause_node_id="c-2", match_source="manual", reason="not_applicable"), admin_user)
    capa_b = await _make_capa(db, default_factory.id, admin_user.user_id)
    fmea_b = await _make_fmea(db, default_factory.id, admin_user.user_id, fm_id="fm-b", cause_id="c-b")
    await _link_capa_fmea(db, capa_b, fmea_b, fm_id="fm-b")
    await record_d7_action(db, capa_b, D7NodeActionCreate(
        action="confirmed", fmea_id=fmea_b.fmea_id, failure_mode_node_id="fm-b",
        failure_cause_node_id="c-b", match_source="linked"), admin_user)
    rows = await list_d7_actions(db, capa_a)
    assert len(rows) == 2
    assert all(r.capa_id == capa_a.report_id for r in rows)
    assert all(r.factory_id == capa_a.factory_id for r in rows)
    assert {r.action for r in rows} == {"confirmed", "skipped"}


@pytest.mark.asyncio
async def test_auto_fill_new_control_persists_graph(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d5="New monitoring")
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id)
    await _link_capa_fmea(db, capa, fmea)
    rec, info = await auto_fill_d7(db, capa, D7AutoFillRequest(
        fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked"), admin_user)
    assert info["is_new_control"] is True
    assert info["prevention_control_name_after"] == "New monitoring"
    # re-query the FMEA: graph_data was persisted (guards against in-place JSONB mutation)
    refreshed = await db.get(FMEADocument, fmea.fmea_id)
    ctrl = [n for n in refreshed.graph_data["nodes"] if n["type"] == "PreventionControl"]
    assert len(ctrl) == 1
    assert ctrl[0]["name"] == "New monitoring"
    assert rec.action == "auto_filled"
    assert rec.prevention_control_name_after == "New monitoring"


@pytest.mark.asyncio
async def test_auto_fill_existing_control_captures_before(db, default_factory, admin_user):
    ctrl_id = "ctrl-1"
    graph = {"nodes": [
        {"id": "fm-1", "type": "FailureMode", "name": "Cold solder joint"},
        {"id": "c-1", "type": "FailureCause", "name": "Parameter drift"},
        {"id": ctrl_id, "type": "PreventionControl", "name": "Old monitoring"},
    ], "edges": [
        {"source": "c-1", "target": "fm-1", "type": "CAUSE_OF"},
        {"source": "c-1", "target": ctrl_id, "type": "PREVENTED_BY"},
    ]}
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d5="New monitoring")
    fmea = FMEADocument(
        fmea_id=uuid.uuid4(), document_no=f"PFMEA-EX-{uuid.uuid4().hex[:6]}", title="t",
        fmea_type="PFMEA", product_line_code="DC-DC-100", factory_id=default_factory.id,
        status="draft", created_by=admin_user.user_id, graph_data=graph,
    )
    db.add(fmea); await db.flush()
    await _link_capa_fmea(db, capa, fmea)
    rec, info = await auto_fill_d7(db, capa, D7AutoFillRequest(
        fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked"), admin_user)
    assert info["is_new_control"] is False
    assert rec.prevention_control_name_before == "Old monitoring"
    assert rec.prevention_control_name_after == "New monitoring"


@pytest.mark.asyncio
async def test_auto_fill_d5_empty_raises(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d5=None)
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id)
    with pytest.raises(ValueError):
        await auto_fill_d7(db, capa, D7AutoFillRequest(
            fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
            failure_cause_node_id="c-1", match_source="linked"), admin_user)


@pytest.mark.asyncio
async def test_auto_fill_idempotent_conflict(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d5="Monitoring")
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id)
    await _link_capa_fmea(db, capa, fmea)
    req = D7AutoFillRequest(fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
                            failure_cause_node_id="c-1", match_source="linked")
    await auto_fill_d7(db, capa, req, admin_user)
    with pytest.raises(ConflictError):
        await auto_fill_d7(db, capa, req, admin_user)


@pytest.mark.asyncio
async def test_auto_fill_upgrades_confirmed_to_auto_filled(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d5="Monitoring")
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id)
    await _link_capa_fmea(db, capa, fmea)
    await record_d7_action(db, capa, D7NodeActionCreate(
        action="confirmed", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked"), admin_user)
    rec, info = await auto_fill_d7(db, capa, D7AutoFillRequest(
        fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked"), admin_user)
    assert rec.action == "auto_filled"
    rows = (await db.execute(_sel(CapaD7NodeAction).where(CapaD7NodeAction.capa_id == capa.report_id))).scalars().all()
    assert len(rows) == 1   # the same row was upgraded, nothing added


@pytest.mark.asyncio
async def test_auto_fill_integrity_error_maps_to_conflict_not_500(db, default_factory, admin_user, monkeypatch):
    """A concurrent auto-fill hitting ix_capa_d7_node_unique must map to ConflictError(409) without leaking IntegrityError/500;
    rollback must undo the FMEA graph change (no stale graph write).
    db fixture is flush-only and cannot run real concurrency -- monkeypatch the first commit to raise IntegrityError to simulate the constraint hit."""
    from sqlalchemy.exc import IntegrityError as _IntErr
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d5="Monitoring")
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id)
    await _link_capa_fmea(db, capa, fmea)
    graph_before = copy.deepcopy(fmea.graph_data)
    req = D7AutoFillRequest(fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
                            failure_cause_node_id="c-1", match_source="linked")
    real_commit = db.commit
    calls = {"n": 0}
    async def _patched_commit(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _IntErr("simulated unique violation", {}, Exception("unique"))
        return await real_commit(*a, **kw)
    monkeypatch.setattr(db, "commit", _patched_commit)
    # db fixture wraps an outer transaction; a real db.rollback() in the service would roll back the outer tx too,
    # fmea row deleted -> db.refresh raises InvalidRequestError. Use a SAVEPOINT instead: route the service's
    # rollback to savepoint.rollback(), rolling back only the pending graph change inside the savepoint;
    # the outer tx and the fmea row stay, so refresh re-reads the original graph from the DB (verifying the stale write was undone).
    # ConflictError mapping is still verified via the service's real raise path.
    sp = await db.begin_nested()
    async def _sp_rollback(*a, **kw):
        await sp.rollback()
    monkeypatch.setattr(db, "rollback", _sp_rollback)
    with pytest.raises(ConflictError):
        await auto_fill_d7(db, capa, req, admin_user)
    # savepoint after the savepoint rollback the pending graph change is undone; refresh re-reads the original graph
    await db.refresh(fmea)
    assert fmea.graph_data == graph_before


@pytest.mark.asyncio
async def test_record_d7_action_rejects_non_d7_stage(db, default_factory, admin_user):
    # D7 actions may not be recorded outside D7_PREVENTION (prevents cross-stage writes)
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, status="D5_CORRECTION")
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id)
    with pytest.raises(ValueError, match="D7"):
        await record_d7_action(db, capa, D7NodeActionCreate(
            action="confirmed", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
            failure_cause_node_id="c-1", match_source="linked"), admin_user)


@pytest.mark.asyncio
async def test_auto_fill_d7_rejects_non_d7_stage(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d5="New monitoring", status="D5_CORRECTION")
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id)
    with pytest.raises(ValueError, match="D7"):
        await auto_fill_d7(db, capa, D7AutoFillRequest(
            fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
            failure_cause_node_id="c-1", match_source="linked"), admin_user)


@pytest.mark.asyncio
async def test_auto_fill_d7_rejects_nonexistent_cause_node(db, default_factory, admin_user):
    # cause node not in the graph -> no dangling PREVENTED_BY edge may be written
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d5="New monitoring")
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id)
    with pytest.raises(ValueError, match="Target failure cause node"):
        await auto_fill_d7(db, capa, D7AutoFillRequest(
            fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
            failure_cause_node_id="c-x", match_source="linked"), admin_user)


@pytest.mark.asyncio
async def test_auto_fill_d7_rejects_missing_cause_of_edge(db, default_factory, admin_user):
    # cause/mode both nodes exist but no CAUSE_OF relation -> rejected
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d5="New monitoring")
    # _make_fmea includes c-1->fm-1 CAUSE_OF by default; use a separate cause node c-2 without an edge
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id, fm_id="fm-1", cause_id="c-1")
    # add an isolated cause c-2
    graph = copy.deepcopy(fmea.graph_data)
    graph["nodes"].append({"id": "c-2", "type": "FailureCause", "name": "Isolated cause"})
    fmea.graph_data = graph
    await db.flush()
    with pytest.raises(ValueError, match="CAUSE_OF"):
        await auto_fill_d7(db, capa, D7AutoFillRequest(
            fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
            failure_cause_node_id="c-2", match_source="linked"), admin_user)


@pytest.mark.asyncio
async def test_record_d7_action_rejects_cross_product_line_fmea(db, default_factory, admin_user):
    # FMEA of the same factory but another product line: prevents bypassing pl_scope → PermissionError
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)  # product_line_code=DC-DC-100
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id, pl_code="OTHER-PL")
    with pytest.raises(PermissionError, match="another product line"):
        await record_d7_action(db, capa, D7NodeActionCreate(
            action="confirmed", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
            failure_cause_node_id="c-1", match_source="linked"), admin_user)


@pytest.mark.asyncio
async def test_auto_fill_d7_rejects_cross_product_line_fmea(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d5="New monitoring")
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id, pl_code="OTHER-PL")
    with pytest.raises(PermissionError, match="another product line"):
        await auto_fill_d7(db, capa, D7AutoFillRequest(
            fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
            failure_cause_node_id="c-1", match_source="linked"), admin_user)


@pytest.mark.asyncio
async def test_fmea_delete_cascades_d7_actions(db, default_factory, admin_user):
    # capa_d7_node_action.fmea_id ON DELETE CASCADE: deleting the FMEA must not raise IntegrityError,
    # and its D7 action rows must be cascade-deleted (D7 action state is meaningless after the FMEA is deleted)
    from app.services.fmea_service import delete_fmea
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id)
    await _link_capa_fmea(db, capa, fmea)
    await record_d7_action(db, capa, D7NodeActionCreate(
        action="confirmed", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked"), admin_user)
    await delete_fmea(db, fmea.fmea_id, admin_user.user_id)
    rows = (await db.execute(select(CapaD7NodeAction).where(
        CapaD7NodeAction.fmea_id == fmea.fmea_id))).scalars().all()
    assert len(rows) == 0


@pytest.mark.asyncio
async def test_record_d7_action_accepts_wizard_length_node_ids(db, default_factory, admin_user):
    # FMEA wizard wizard node IDs look like w${uuid}_${type}, far beyond 36 characters; the String(128) column must hold
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    fm_id = f"w{uuid.uuid4()}_FailureMode"
    cause_id = f"w{uuid.uuid4()}_FailureCause"
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id, fm_id=fm_id, cause_id=cause_id)
    # capa.fmea_node_id column is String(36) and cannot hold wizard IDs; use d4_root_cause keyword matching instead
    # to hit the linked FMEA's FailureMode (fmea_node_id=None path), still yielding a (fmea_id, fm_id, cause_id) recommendation.
    capa.fmea_ref_id = fmea.fmea_id
    capa.d4_root_cause = "Cold solder joint"
    await db.flush()
    rec = await record_d7_action(db, capa, D7NodeActionCreate(
        action="confirmed", fmea_id=fmea.fmea_id, failure_mode_node_id=fm_id,
        failure_cause_node_id=cause_id, match_source="linked"), admin_user)
    assert rec.failure_mode_node_id == fm_id
    assert len(rec.failure_mode_node_id) > 36


@pytest.mark.asyncio
async def test_node_action_defaults_to_pending_status(db, default_factory, admin_user):
    """The new status column defaults to 'pending' on insert via the model (US-E2E-01.3 node-action.status slice)."""
    capa = CAPAEightD(
        report_id=uuid.uuid4(), document_no=f"8D-NA-{uuid.uuid4().hex[:6]}",
        title="t", product_line_code="DC-DC-100", factory_id=default_factory.id,
        created_by=admin_user.user_id, status="D7_PREVENTION", d5_correction="ActionA",
        d6_verification="Verifiziert",
    )
    db.add(capa); await db.flush()
    fmea = FMEADocument(
        fmea_id=uuid.uuid4(), document_no=f"PFMEA-NA-{uuid.uuid4().hex[:6]}",
        title="t", fmea_type="PFMEA", product_line_code="DC-DC-100",
        factory_id=default_factory.id, status="draft", created_by=admin_user.user_id,
        graph_data={"nodes": [
            {"id": "fm-1", "type": "FailureMode", "name": "Cold solder joint"},
            {"id": "c-1", "type": "FailureCause", "name": "Parameter drift"},
        ], "edges": [{"source": "c-1", "target": "fm-1", "type": "CAUSE_OF"}]},
    )
    db.add(fmea); await db.flush()
    capa.fmea_ref_id = fmea.fmea_id; capa.fmea_node_id = "fm-1"; await db.flush()

    await record_d7_action(db, capa, D7NodeActionCreate(
        action="confirmed", fmea_id=fmea.fmea_id,
        failure_mode_node_id="fm-1", failure_cause_node_id="c-1",
        match_source="linked",
    ), admin_user)
    row = (await db.execute(select(CapaD7NodeAction).where(
        CapaD7NodeAction.capa_id == capa.report_id
    ))).scalar_one()
    assert row.status == "pending"


@pytest.mark.asyncio
async def test_record_d7_action_rejects_d7_completed(db, default_factory, admin_user):
    """D7_COMPLETED record_d7_action must be rejected in D7_COMPLETED (D7 writes are only allowed in D7_PREVENTION).
    The existing test_record_d7_action_rejects_non_d7_stage (:329) covers the generic path with D5_CORRECTION;
    this test explicitly asserts that D7_COMPLETED (new state) takes the same rejection."""
    capa = CAPAEightD(
        report_id=uuid.uuid4(), document_no=f"8D-NA-REJ-{uuid.uuid4().hex[:6]}",
        title="t", product_line_code="DC-DC-100", factory_id=default_factory.id,
        created_by=admin_user.user_id, status="D7_COMPLETED", d5_correction="ActionA",
        d6_verification="Verifiziert",
    )
    db.add(capa); await db.flush()
    fmea = FMEADocument(
        fmea_id=uuid.uuid4(), document_no=f"PFMEA-NA-REJ-{uuid.uuid4().hex[:6]}",
        title="t", fmea_type="PFMEA", product_line_code="DC-DC-100",
        factory_id=default_factory.id, status="draft", created_by=admin_user.user_id,
        graph_data={"nodes": [
            {"id": "fm-1", "type": "FailureMode", "name": "Cold solder joint"},
            {"id": "c-1", "type": "FailureCause", "name": "Parameter drift"},
        ], "edges": [{"source": "c-1", "target": "fm-1", "type": "CAUSE_OF"}]},
    )
    db.add(fmea); await db.flush()
    capa.fmea_ref_id = fmea.fmea_id; capa.fmea_node_id = "fm-1"; await db.flush()
    with pytest.raises(ValueError, match="D7"):
        await record_d7_action(db, capa, D7NodeActionCreate(
            action="confirmed", fmea_id=fmea.fmea_id,
            failure_mode_node_id="fm-1", failure_cause_node_id="c-1", match_source="linked",
        ), admin_user)
