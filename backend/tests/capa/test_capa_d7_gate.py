"""D7→D7_COMPLETED completion gate tests (decision 18): completeness + capa_id filter + recommendation_hash match + fail-closed.

The gate runs before the advance_capa D7_PREVENTION -> D7_COMPLETED transition:
- lock capa + FMEA dependency set (FOR UPDATE)
- completeness check(DB count vs loaded fmea_docs; missing linked FMEA -> fail-closed)
- recompute D7 recommendations (canonical scope: capa.factory_id + capa.product_line_code)
- every recommendation requires a capa_id-scoped action with a matching recommendation_hash + action IN (confirmed/skipped/auto_filled)
- unhandled/stale -> ValueError (API maps to 400), no advance, no audit.
"""
import copy
import uuid
import pytest
from sqlalchemy import select
from app.models.capa import CAPAEightD, CapaD7NodeAction
from app.models.fmea import FMEADocument
from app.schemas.capa import AdvanceRequest
from app.schemas.capa_verification import D7AutoFillRequest, D7NodeActionCreate
from app.services.capa_d7_action_service import (
    auto_fill_d7,
    recommendation_fingerprint,
    record_d7_action,
)
from app.services.capa_service import advance_capa, get_d7_recommendations

pytestmark = pytest.mark.requires_db


async def _make_capa(db, factory_id, user_id, pl_code="DC-DC-100", d5="ActionA",
                     d4_root_cause=None, status="D7_PREVENTION"):
    capa = CAPAEightD(
        report_id=uuid.uuid4(), document_no=f"8D-GATE7-{uuid.uuid4().hex[:6]}",
        title="t", product_line_code=pl_code, factory_id=factory_id,
        created_by=user_id, status=status, d5_correction=d5,
        d4_root_cause=d4_root_cause,
    )
    db.add(capa); await db.flush()
    return capa


def _graph(fm_id="fm-1", fm_name="Cold solder joint", cause_id="c-1", cause_name="Parameter drift",
           extra_causes=None):
    nodes = [
        {"id": fm_id, "type": "FailureMode", "name": fm_name},
        {"id": cause_id, "type": "FailureCause", "name": cause_name},
    ]
    edges = [{"source": cause_id, "target": fm_id, "type": "CAUSE_OF"}]
    for c in (extra_causes or []):
        nodes.append({"id": c["id"], "type": "FailureCause", "name": c["name"]})
        edges.append({"source": c["id"], "target": fm_id, "type": "CAUSE_OF"})
    return {"nodes": nodes, "edges": edges}


async def _make_fmea(db, factory_id, user_id, graph, pl_code="DC-DC-100",
                     doc_no=None):
    fmea = FMEADocument(
        fmea_id=uuid.uuid4(),
        document_no=doc_no or f"PFMEA-GATE7-{uuid.uuid4().hex[:6]}",
        title="t", fmea_type="PFMEA", product_line_code=pl_code,
        factory_id=factory_id, status="draft", created_by=user_id,
        graph_data=graph,
    )
    db.add(fmea); await db.flush()
    return fmea


async def _link(db, capa, fmea, fm_id="fm-1"):
    capa.fmea_ref_id = fmea.fmea_id
    capa.fmea_node_id = fm_id
    await db.flush()
    return capa


async def _rec_for(db, capa, *, fmea_id, failure_mode_node_id, failure_cause_node_id):
    """Recompute the current D7 recommendations and return the one matching key (to assert the expected hash)."""
    from app.services.capa_d7_action_service import _compute_current_d7_recs, _find_rec
    recs = await _compute_current_d7_recs(db, capa)
    return _find_rec(recs, fmea_id=fmea_id,
                     failure_mode_node_id=failure_mode_node_id,
                     failure_cause_node_id=failure_cause_node_id)


# ── gate blocks ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_d7_gate_blocks_unprocessed(db, default_factory, admin_user):
    # 2 recommendations (same FMEA, 2 causes), 0 actions -> gate blocks
    g = _graph(extra_causes=[{"id": "c-2", "name": "Second factor"}])
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id, g)
    await _link(db, capa, fmea, fm_id="fm-1")
    with pytest.raises(ValueError, match="unhandled|stale|stale"):
        await advance_capa(db, capa, admin_user.user_id, AdvanceRequest(target_state="D7_COMPLETED"))


@pytest.mark.asyncio
async def test_d7_gate_partial_preload_failclosed(db, default_factory, admin_user, monkeypatch):
    # PL has 3 FMEAs, preload only returns 2 → completeness mismatch → fail-closed
    g = _graph()
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    fmea1 = await _make_fmea(db, default_factory.id, admin_user.user_id, g)
    await _make_fmea(db, default_factory.id, admin_user.user_id, g,
                     doc_no="PFMEA-GATE7-EXTRA1")
    await _make_fmea(db, default_factory.id, admin_user.user_id, g,
                     doc_no="PFMEA-GATE7-EXTRA2")
    await _link(db, capa, fmea1, fm_id="fm-1")

    from app.services import capa_service as cs
    real_load = cs._load_d7_gate_fmea_docs
    loaded = {"n": 0}

    async def _partial(db, capa):
        loaded["n"] += 1
        rows = await real_load(db, capa)
        return rows[:2]  # only returns 2/3

    monkeypatch.setattr(cs, "_load_d7_gate_fmea_docs", _partial)
    with pytest.raises(ValueError, match="preload incomplete"):
        await advance_capa(db, capa, admin_user.user_id, AdvanceRequest(target_state="D7_COMPLETED"))
    assert loaded["n"] == 1


@pytest.mark.asyncio
async def test_d7_gate_stale_hash_blocks(db, default_factory, admin_user):
    # action hash old (after FMEA rename) -> stale -> gate blocks
    g = _graph()
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id, g)
    await _link(db, capa, fmea, fm_id="fm-1")
    await record_d7_action(db, capa, D7NodeActionCreate(
        action="confirmed", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked"), admin_user)
    # rename the FailureMode -> the rec's failure_mode_name changes -> current_hash changes -> old action stale
    new_graph = copy.deepcopy(fmea.graph_data)
    for n in new_graph["nodes"]:
        if n["id"] == "fm-1":
            n["name"] = "Cold solder joint (renamed)"
    fmea.graph_data = new_graph
    await db.flush()
    with pytest.raises(ValueError, match="stale"):
        await advance_capa(db, capa, admin_user.user_id, AdvanceRequest(target_state="D7_COMPLETED"))


@pytest.mark.asyncio
async def test_d7_gate_blocks_mixed_unprocessed(db, default_factory, admin_user):
    # 2 recommendations: 1 confirmed + 1 unhandled -> still blocked
    g = _graph(extra_causes=[{"id": "c-2", "name": "Second factor"}])
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id, g)
    await _link(db, capa, fmea, fm_id="fm-1")
    await record_d7_action(db, capa, D7NodeActionCreate(
        action="confirmed", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked"), admin_user)
    with pytest.raises(ValueError, match="unhandled|stale|stale"):
        await advance_capa(db, capa, admin_user.user_id, AdvanceRequest(target_state="D7_COMPLETED"))


@pytest.mark.asyncio
async def test_d7_gate_cross_capa_not_satisfied(db, default_factory, admin_user):
    # CAPA-B has an action with the same key, CAPA-A has none -> CAPA-A still blocked (capa_id filter, R8)
    g = _graph()
    capa_a = await _make_capa(db, default_factory.id, admin_user.user_id)
    capa_b = await _make_capa(db, default_factory.id, admin_user.user_id,
                              d5="ActionB")
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id, g)
    await _link(db, capa_a, fmea, fm_id="fm-1")
    await _link(db, capa_b, fmea, fm_id="fm-1")
    # only record actions on CAPA-B
    await record_d7_action(db, capa_b, D7NodeActionCreate(
        action="confirmed", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked"), admin_user)
    with pytest.raises(ValueError):
        await advance_capa(db, capa_a, admin_user.user_id, AdvanceRequest(target_state="D7_COMPLETED"))


# ── gate passes ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_d7_gate_passes_when_all_actioned(db, default_factory, admin_user):
    # 2 recommendations all confirmed (hash match) -> advance to D8
    g = _graph(extra_causes=[{"id": "c-2", "name": "Second factor"}])
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id, g)
    await _link(db, capa, fmea, fm_id="fm-1")
    await record_d7_action(db, capa, D7NodeActionCreate(
        action="confirmed", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked"), admin_user)
    await record_d7_action(db, capa, D7NodeActionCreate(
        action="confirmed", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-2", match_source="linked"), admin_user)
    advanced = await advance_capa(db, capa, admin_user.user_id, AdvanceRequest(target_state="D7_COMPLETED"))
    assert advanced.status == "D7_COMPLETED"


@pytest.mark.asyncio
async def test_d7_gate_passes_all_skipped(db, default_factory, admin_user):
    # R6: all skipped (with reason, hash match) -> advance
    g = _graph(extra_causes=[{"id": "c-2", "name": "Second factor"}])
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id, g)
    await _link(db, capa, fmea, fm_id="fm-1")
    await record_d7_action(db, capa, D7NodeActionCreate(
        action="skipped", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked", reason="not_applicable"), admin_user)
    await record_d7_action(db, capa, D7NodeActionCreate(
        action="skipped", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-2", match_source="linked", reason="not_applicable"), admin_user)
    advanced = await advance_capa(db, capa, admin_user.user_id, AdvanceRequest(target_state="D7_COMPLETED"))
    assert advanced.status == "D7_COMPLETED"


@pytest.mark.asyncio
async def test_d7_gate_passes_all_auto_filled(db, default_factory, admin_user):
    # R6: all auto_filled (hash match) -> advance
    g = _graph(extra_causes=[{"id": "c-2", "name": "Second factor"}])
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d5="New monitoring")
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id, g)
    await _link(db, capa, fmea, fm_id="fm-1")
    await auto_fill_d7(db, capa, D7AutoFillRequest(
        fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked"), admin_user)
    await auto_fill_d7(db, capa, D7AutoFillRequest(
        fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-2", match_source="linked"), admin_user)
    advanced = await advance_capa(db, capa, admin_user.user_id, AdvanceRequest(target_state="D7_COMPLETED"))
    assert advanced.status == "D7_COMPLETED"


@pytest.mark.asyncio
async def test_d7_gate_no_recs_passes(db, default_factory, admin_user):
    # PL 0 FMEA + nothing linked -> really no recommendations -> advance
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    advanced = await advance_capa(db, capa, admin_user.user_id, AdvanceRequest(target_state="D7_COMPLETED"))
    assert advanced.status == "D7_COMPLETED"


# ── hash written (R3 + R11)──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_d7_action_records_recommendation_hash(db, default_factory, admin_user):
    # record_d7_action recommendation_hash of the row after record_d7_action == canonical helper output
    g = _graph()
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id, g)
    await _link(db, capa, fmea, fm_id="fm-1")
    action = await record_d7_action(db, capa, D7NodeActionCreate(
        action="confirmed", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked"), admin_user)
    rec = await _rec_for(db, capa, fmea_id=fmea.fmea_id,
                         failure_mode_node_id="fm-1", failure_cause_node_id="c-1")
    assert rec is not None
    expected = recommendation_fingerprint(
        fmea_id=rec["fmea_id"], failure_mode_node_id=rec["failure_mode_node_id"],
        failure_cause_node_id=rec["failure_cause_node_id"],
        failure_mode_name=rec["failure_mode_name"],
        failure_cause_name=rec["failure_cause_name"],
        match_reason=rec["match_reason"],
        prevention_control_node_id=rec.get("prevention_control_node_id"),
        prevention_control_name=rec.get("prevention_control_name"),
    )
    assert action.recommendation_hash == expected
    # the gate uses the same helper and input -> equal hash (R11 single source)
    assert len(action.recommendation_hash) == 16


@pytest.mark.asyncio
async def test_d7_auto_fill_records_recommendation_hash(db, default_factory, admin_user):
    # auto_fill_d7 recommendation_hash of the row after auto_fill_d7 == canonical helper output
    g = _graph()
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d5="New monitoring")
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id, g)
    await _link(db, capa, fmea, fm_id="fm-1")
    action, _ = await auto_fill_d7(db, capa, D7AutoFillRequest(
        fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked"), admin_user)
    rec = await _rec_for(db, capa, fmea_id=fmea.fmea_id,
                         failure_mode_node_id="fm-1", failure_cause_node_id="c-1")
    assert rec is not None
    expected = recommendation_fingerprint(
        fmea_id=rec["fmea_id"], failure_mode_node_id=rec["failure_mode_node_id"],
        failure_cause_node_id=rec["failure_cause_node_id"],
        failure_mode_name=rec["failure_mode_name"],
        failure_cause_name=rec["failure_cause_name"],
        match_reason=rec["match_reason"],
        prevention_control_node_id=rec.get("prevention_control_node_id"),
        prevention_control_name=rec.get("prevention_control_name"),
    )
    assert action.recommendation_hash == expected


@pytest.mark.asyncio
async def test_d7_record_rejects_key_not_in_rec_set(db, default_factory, admin_user):
    # R13: key not in the current recommendation set (unlinked FMEA + no keywords here) -> 400, nothing stored action
    g = _graph()
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id, g)
    # not linked, d4_root_cause empty -> empty rec set -> no key is in it
    with pytest.raises(ValueError, match="not in current recommendation"):
        await record_d7_action(db, capa, D7NodeActionCreate(
            action="confirmed", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
            failure_cause_node_id="c-1", match_source="linked"), admin_user)
    rows = (await db.execute(select(CapaD7NodeAction).where(
        CapaD7NodeAction.capa_id == capa.report_id))).scalars().all()
    assert len(rows) == 0


@pytest.mark.asyncio
async def test_d7_gate_passes_single_rec_confirmed(db, default_factory, admin_user):
    # single recommendation confirmed -> advance (simplest path)
    g = _graph()
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id, g)
    await _link(db, capa, fmea, fm_id="fm-1")
    await record_d7_action(db, capa, D7NodeActionCreate(
        action="confirmed", fmea_id=fmea.fmea_id, failure_mode_node_id="fm-1",
        failure_cause_node_id="c-1", match_source="linked"), admin_user)
    advanced = await advance_capa(db, capa, admin_user.user_id, AdvanceRequest(target_state="D7_COMPLETED"))
    assert advanced.status == "D7_COMPLETED"


@pytest.mark.asyncio
async def test_d7_completion_gate_blocks_until_all_actioned_then_advances_to_d7_completed(
    db, default_factory, admin_user,
):
    """With all node actions handled D7_PREVENTION->D7_COMPLETED passes; unhandled ones block."""
    g = _graph()
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id, g)
    await _link(db, capa, fmea, fm_id="fm-1")
    # unhandled -> blocked
    with pytest.raises(ValueError, match="unhandled|stale|stale"):
        await advance_capa(db, capa, admin_user.user_id,
                           AdvanceRequest(target_state="D7_COMPLETED"))
    # handled -> passes to D7_COMPLETED
    await record_d7_action(db, capa, D7NodeActionCreate(
        action="confirmed", fmea_id=fmea.fmea_id,
        failure_mode_node_id="fm-1", failure_cause_node_id="c-1",
        match_source="linked",
    ), admin_user)
    await advance_capa(db, capa, admin_user.user_id,
                       AdvanceRequest(target_state="D7_COMPLETED"))
    await db.refresh(capa)
    assert capa.status == "D7_COMPLETED"