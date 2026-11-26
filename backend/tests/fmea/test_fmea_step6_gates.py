# backend/tests/fmea/test_fmea_step6_gates.py
"""AIAG-VDA Step6 risk treatment gates (spec US-E2E-02.6 / 02.13).

Covers three gates:
- Defect B: status=completed → action_taken/completion_date/revised_occurrence/revised_detection/revised_ap required
- Defect C: status=not_executed → the linked FailureCause's control_sufficiency_reason or risk_acceptance_reason non-empty
- Defect D: S=9-10 + AP=H/M → the linked FailureCause's management_review_evidence non-empty

perm_client_builder + _mk copied from tests/test_fmea_approval_gates.py:21-56.
"""
import uuid
from datetime import UTC, datetime
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from app.core.deps import get_current_user, get_db, get_request_scope
from app.main import app
from app.models.fmea import FMEADocument
from app.models.role import RolePermission
from tests.conftest import _scope_for

pytestmark = pytest.mark.requires_db


@pytest.fixture
async def perm_client_builder(db, admin_user, default_factory):
    """Factory: build an AsyncClient with the given fmea permission level (copied from test_fmea_approval_gates.py)."""
    async def _build(fmea_level: int):
        existing = (await db.execute(select(RolePermission).where(
            RolePermission.role_id == admin_user.role_id, RolePermission.module == "fmea"))).scalar_one_or_none()
        if existing is None:
            db.add(RolePermission(role_id=admin_user.role_id, module="fmea", permission_level=fmea_level))
        else:
            existing.permission_level = fmea_level
        await db.flush()
        scope = _scope_for(admin_user, default_factory, accessible_factory_ids=None)
        app.dependency_overrides[get_current_user] = lambda: admin_user
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_request_scope] = lambda: scope
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    yield _build
    app.dependency_overrides.clear()


async def _mk(db, factory_id, user_id, status, wizard_done=True):
    fmea = FMEADocument(
        fmea_id=uuid.uuid4(), document_no=f"PFMEA-STEP6-{uuid.uuid4().hex[:6]}",
        fmea_type="PFMEA", title="t", product_line_code="DC-DC-100",
        factory_id=factory_id, status=status,
        graph_data={"nodes": [], "edges": [],
                    "wizardScope": {"wizard_completed": wizard_done}},
        version=1, created_by=user_id,
        approved_by=user_id if status == "approved" else None,
        approved_at=datetime.now(UTC) if status == "approved" else None,
    )
    db.add(fmea)
    await db.commit()
    return fmea


@pytest.mark.asyncio
async def test_completed_action_requires_completion_fields(perm_client_builder, db, default_factory, admin_user):
    """Defect B: status=completed but action_taken/completion_date/revised_* missing -> 422."""
    fmea = await _mk(db, default_factory.id, admin_user.user_id, "draft")
    client = await perm_client_builder(fmea_level=3)  # EDIT
    graph = {
        "nodes": [
            {"id": "fc1", "type": "FailureCause", "name": "c", "occurrence": 5},
            {"id": "ra1", "type": "RecommendedAction", "name": "act",
             "status": "completed", "responsible": "J. Smith", "due_date": "2026-08-31",
             "revised_occurrence": 0, "revised_detection": 0, "revised_ap": None},
        ],
        "edges": [{"source": "fc1", "target": "ra1", "type": "OPTIMIZED_BY"}],
        "wizardScope": {"wizard_completed": True},
    }
    resp = await client.put(f"/api/fmea/{fmea.fmea_id}", json={"graph_data": graph})
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_completed_action_with_all_fields_succeeds(perm_client_builder, db, default_factory, admin_user):
    """Positive: status=completed with all 5 fields -> 200 (no over-blocking)."""
    fmea = await _mk(db, default_factory.id, admin_user.user_id, "draft")
    client = await perm_client_builder(fmea_level=3)
    graph = {
        "nodes": [
            {"id": "fc1", "type": "FailureCause", "name": "c", "occurrence": 5},
            {"id": "ra1", "type": "RecommendedAction", "name": "act",
             "status": "completed", "responsible": "J. Smith", "due_date": "2026-08-31",
             "action_taken": "Added an AOI re-inspection station", "completion_date": "2026-08-15",
             "revised_occurrence": 3, "revised_detection": 2, "revised_ap": "L"},
        ],
        "edges": [{"source": "fc1", "target": "ra1", "type": "OPTIMIZED_BY"}],
        "wizardScope": {"wizard_completed": True},
    }
    resp = await client.put(f"/api/fmea/{fmea.fmea_id}", json={"graph_data": graph})
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_not_executed_requires_reason(perm_client_builder, db, default_factory, admin_user):
    """Defect C: status=not_executed without control_sufficiency_reason/risk_acceptance_reason -> 422."""
    fmea = await _mk(db, default_factory.id, admin_user.user_id, "draft")
    client = await perm_client_builder(fmea_level=3)
    graph = {
        "nodes": [
            {"id": "fc1", "type": "FailureCause", "name": "c", "occurrence": 5,
             "control_sufficiency_reason": None, "risk_acceptance_reason": None},
            {"id": "ra1", "type": "RecommendedAction", "name": "act", "status": "not_executed"},
        ],
        "edges": [{"source": "fc1", "target": "ra1", "type": "OPTIMIZED_BY"}],
        "wizardScope": {"wizard_completed": True},
    }
    resp = await client.put(f"/api/fmea/{fmea.fmea_id}", json={"graph_data": graph})
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_not_executed_with_reason_succeeds(perm_client_builder, db, default_factory, admin_user):
    """Positive: status=not_executed with a non-empty control_sufficiency_reason -> 200."""
    fmea = await _mk(db, default_factory.id, admin_user.user_id, "draft")
    client = await perm_client_builder(fmea_level=3)
    graph = {
        "nodes": [
            {"id": "fc1", "type": "FailureCause", "name": "c", "occurrence": 5,
             "control_sufficiency_reason": "Existing PC already covers the H-level risk"},
            {"id": "ra1", "type": "RecommendedAction", "name": "act", "status": "not_executed"},
        ],
        "edges": [{"source": "fc1", "target": "ra1", "type": "OPTIMIZED_BY"}],
        "wizardScope": {"wizard_completed": True},
    }
    resp = await client.put(f"/api/fmea/{fmea.fmea_id}", json={"graph_data": graph})
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_s9_ap_h_requires_management_review(perm_client_builder, db, default_factory, admin_user):
    """Defect D: S=9-10 + AP=H/M without management_review_evidence -> 422."""
    fmea = await _mk(db, default_factory.id, admin_user.user_id, "draft")
    client = await perm_client_builder(fmea_level=3)
    # S=9 (FE severity), O=5 (FC occurrence), D=5 (DC detection) → calculate_ap(9,5,5)="H".
    # RA completed with all 5 fields (passes the completed gate), but the FC has no management_review_evidence.
    graph = {
        "nodes": [
            {"id": "fc1", "type": "FailureCause", "name": "c", "occurrence": 5},
            {"id": "fm1", "type": "FailureMode", "name": "m"},
            {"id": "fe1", "type": "FailureEffect", "name": "e", "severity": 9},
            {"id": "dc1", "type": "DetectionControl", "name": "d", "detection": 5},
            {"id": "ra1", "type": "RecommendedAction", "name": "act", "status": "completed",
             "action_taken": "done", "completion_date": "2026-08-15",
             "revised_occurrence": 3, "revised_detection": 2, "revised_ap": "L"},
        ],
        "edges": [
            {"source": "fc1", "target": "fm1", "type": "CAUSE_OF"},
            {"source": "fm1", "target": "fe1", "type": "EFFECT_OF"},
            {"source": "fc1", "target": "dc1", "type": "DETECTED_BY"},
            {"source": "fc1", "target": "ra1", "type": "OPTIMIZED_BY"},
        ],
        "wizardScope": {"wizard_completed": True},
    }
    resp = await client.put(f"/api/fmea/{fmea.fmea_id}", json={"graph_data": graph})
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_s9_ap_h_with_management_review_succeeds(perm_client_builder, db, default_factory, admin_user):
    """Positive: S=9 + AP=H with non-empty management_review_evidence -> 200."""
    fmea = await _mk(db, default_factory.id, admin_user.user_id, "draft")
    client = await perm_client_builder(fmea_level=3)
    graph = {
        "nodes": [
            {"id": "fc1", "type": "FailureCause", "name": "c", "occurrence": 5,
             "management_review_evidence": "Management review minutes 2026-07-27"},
            {"id": "fm1", "type": "FailureMode", "name": "m"},
            {"id": "fe1", "type": "FailureEffect", "name": "e", "severity": 9},
            {"id": "dc1", "type": "DetectionControl", "name": "d", "detection": 5},
            {"id": "ra1", "type": "RecommendedAction", "name": "act", "status": "completed",
             "action_taken": "done", "completion_date": "2026-08-15",
             "revised_occurrence": 3, "revised_detection": 2, "revised_ap": "L"},
        ],
        "edges": [
            {"source": "fc1", "target": "fm1", "type": "CAUSE_OF"},
            {"source": "fm1", "target": "fe1", "type": "EFFECT_OF"},
            {"source": "fc1", "target": "dc1", "type": "DETECTED_BY"},
            {"source": "fc1", "target": "ra1", "type": "OPTIMIZED_BY"},
        ],
        "wizardScope": {"wizard_completed": True},
    }
    resp = await client.put(f"/api/fmea/{fmea.fmea_id}", json={"graph_data": graph})
    assert resp.status_code == 200, resp.text
