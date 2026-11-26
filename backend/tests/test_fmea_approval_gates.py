# backend/tests/test_fmea_approval_gates.py
"""approval loop gates (spec "approval permission matrix").

Permission levels: NONE=0/VIEW=1/CREATE=2/EDIT=3/APPROVE=4/ADMIN=5.
perm_client_builder copied from tests/fmea/test_fmea_transition_permissions.py:34-51.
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
    """Factory: build an AsyncClient with the given fmea permission level (copied from test_fmea_transition_permissions.py)."""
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
        fmea_id=uuid.uuid4(), document_no=f"PFMEA-GATE-{uuid.uuid4().hex[:6]}",
        fmea_type="PFMEA", title="t", product_line_code="DC-DC-100",
        factory_id=factory_id, status=status,
        graph_data={"nodes": [], "edges": [],
                    "wizardScope": {"wizard_completed": wizard_done}},
        version=1, created_by=user_id,
        # approved approved FMEAs must carry approved_by/approved_at (simulating a real approval),
        # otherwise the "keep approved_by" assertion of APPROVED->REWORK has nothing to guard.
        approved_by=user_id if status == "approved" else None,
        approved_at=datetime.now(UTC) if status == "approved" else None,
    )
    db.add(fmea)
    await db.commit()
    return fmea


@pytest.mark.asyncio
async def test_edit_cannot_rework(perm_client_builder, db, default_factory, admin_user):
    fmea = await _mk(db, default_factory.id, admin_user.user_id, "in_review")
    client = await perm_client_builder(fmea_level=3)  # EDIT, not APPROVE
    resp = await client.post(f"/api/fmea/{fmea.fmea_id}/transition",
                             json={"target_status": "rework", "reason": "x"})
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_rework_requires_nonempty_reason(perm_client_builder, db, default_factory, admin_user):
    fmea = await _mk(db, default_factory.id, admin_user.user_id, "in_review")
    client = await perm_client_builder(fmea_level=4)  # APPROVE
    resp = await client.post(f"/api/fmea/{fmea.fmea_id}/transition",
                             json={"target_status": "rework", "reason": "  "})
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_submit_requires_wizard_completed(perm_client_builder, db, default_factory, admin_user):
    fmea = await _mk(db, default_factory.id, admin_user.user_id, "draft", wizard_done=False)
    client = await perm_client_builder(fmea_level=3)  # EDIT
    resp = await client.post(f"/api/fmea/{fmea.fmea_id}/transition",
                             json={"target_status": "in_review"})
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_update_rejected_when_in_review(perm_client_builder, db, default_factory, admin_user):
    fmea = await _mk(db, default_factory.id, admin_user.user_id, "in_review")
    client = await perm_client_builder(fmea_level=3)
    resp = await client.put(f"/api/fmea/{fmea.fmea_id}", json={"title": "New title"})
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_approved_to_rework_keeps_approved_by(perm_client_builder, db, default_factory, admin_user):
    fmea = await _mk(db, default_factory.id, admin_user.user_id, "approved")
    client = await perm_client_builder(fmea_level=4)
    resp = await client.post(f"/api/fmea/{fmea.fmea_id}/transition",
                             json={"target_status": "rework", "reason": "Re-review"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "rework"
    assert resp.json()["approved_by"] is not None  # history kept, not cleared


@pytest.mark.asyncio
async def test_rework_reason_persisted_in_audit(perm_client_builder, db, default_factory, admin_user):
    """Bug fix #1: the rework reason was validated but not persisted (fmea.py:224 did not pass req.reason).
    Expected: TRANSITION AuditLog.changed_fields contains reason."""
    from app.models.audit import AuditLog
    fmea = await _mk(db, default_factory.id, admin_user.user_id, "in_review")
    client = await perm_client_builder(fmea_level=4)
    resp = await client.post(f"/api/fmea/{fmea.fmea_id}/transition",
                             json={"target_status": "rework", "reason": "Risk review revision"})
    assert resp.status_code == 200
    rows = (await db.execute(select(AuditLog).where(
        AuditLog.table_name == "fmea_documents",
        AuditLog.record_id == fmea.fmea_id,
        AuditLog.action == "TRANSITION",
    ))).scalars().all()
    assert rows, "TRANSITION audit missing"
    latest = rows[-1]
    assert latest.changed_fields.get("reason") == "Risk review revision", (
        f"reason not audited:changed_fields={latest.changed_fields}")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["in_review", "approved", "archived"])
async def test_recommend_rejected_when_not_editable(perm_client_builder, db, default_factory, admin_user, status):
    """Bug fix #6: the /recommend endpoint had no status gate (report 02.16 §I).
    PUT already gates draft/rework (fmea.py:130-131 409), but recommend still fed a locked
    FMEA with AI content. Expected: not draft/rework -> 409, consistent with the PUT gate."""
    fmea = await _mk(db, default_factory.id, admin_user.user_id, status)
    client = await perm_client_builder(fmea_level=3)  # EDIT
    resp = await client.post(
        f"/api/fmea/{fmea.fmea_id}/recommend",
        json={"trigger_type": "failure_mode",
              "context": {"function_description": "Weld battery tabs in place"}})
    assert resp.status_code == 409, (
        f"status={status} expected 409, got {resp.status_code}: {resp.text[:200]}")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["draft", "rework"])
async def test_recommend_allowed_when_editable(perm_client_builder, db, default_factory, admin_user, status):
    """Bug fix #6 counterpart: draft/rework are editable and the gate must not block them.
    Expected: no 409 (short anchor/no LLM may give 200 with empty suggestions, but never 409)."""
    fmea = await _mk(db, default_factory.id, admin_user.user_id, status)
    client = await perm_client_builder(fmea_level=3)  # EDIT
    resp = await client.post(
        f"/api/fmea/{fmea.fmea_id}/recommend",
        json={"trigger_type": "failure_mode",
              "context": {"function_description": "Weld battery tabs in place"}})
    assert resp.status_code != 409, (
        f"status={status} must not be 409, got {resp.status_code}: {resp.text[:200]}")


@pytest.mark.asyncio
async def test_update_round_trips_explicit_characteristics_without_rewriting_legacy_nodes(
    perm_client_builder, db, default_factory, admin_user,
):
    fmea = await _mk(db, default_factory.id, admin_user.user_id, "draft")
    client = await perm_client_builder(fmea_level=3)
    characteristic_id = str(uuid.uuid4())
    graph = {
        "nodes": [
            {"id": "step-10", "type": "ProcessStep", "name": "Placement", "severity": 7},
            {"id": "sf-10", "type": "ProcessStepFunction", "name": "Accurate placement",
             "characteristics": [{"id": characteristic_id, "kind": "product", "name": "Offset",
                                  "specification": "≤0.05 mm", "classification": "CC"}]},
        ],
        "edges": [{"source": "step-10", "target": "sf-10", "type": "HAS_FUNCTION"}],
        "wizardScope": {"wizard_completed": True, "task": "Structured characteristics"},
    }

    saved = await client.put(f"/api/fmea/{fmea.fmea_id}", json={"graph_data": graph})
    assert saved.status_code == 200, saved.text
    response_graph = saved.json()["graph_data"]
    assert response_graph["wizardScope"]["wizard_completed"] is True
    assert response_graph["wizardScope"]["task"] == "Structured characteristics"
    assert response_graph["nodes"][0]["severity"] == 7
    assert "characteristics" not in response_graph["nodes"][0]
    characteristic = response_graph["nodes"][1]["characteristics"][0]
    assert characteristic["id"] == characteristic_id
    assert characteristic["name"] == "Offset"
    assert characteristic["specification"] == "≤0.05 mm"
    assert characteristic["classification"] == "CC"
    assert characteristic["related_product_characteristic_ids"] == []

    fetched = await client.get(f"/api/fmea/{fmea.fmea_id}")
    assert fetched.status_code == 200
    assert fetched.json()["graph_data"] == response_graph


@pytest.mark.asyncio
async def test_update_preserves_explicit_empty_characteristics_without_legacy_fallback(
    perm_client_builder, db, default_factory, admin_user,
):
    fmea = await _mk(db, default_factory.id, admin_user.user_id, "draft")
    client = await perm_client_builder(fmea_level=3)
    graph = {
        "nodes": [
            {"id": "step-10", "type": "ProcessStep", "name": "Placement"},
            {"id": "sf-10", "type": "ProcessStepFunction", "name": "Accurate placement",
             "requirement": "Historic function requirement", "specification": "Historic specification", "classification": "CC",
             "characteristics": []},
        ],
        "edges": [{"source": "step-10", "target": "sf-10", "type": "HAS_FUNCTION"}],
        "wizardScope": {"wizard_completed": True},
    }

    saved = await client.put(f"/api/fmea/{fmea.fmea_id}", json={"graph_data": graph})
    assert saved.status_code == 200, saved.text
    function = saved.json()["graph_data"]["nodes"][1]
    assert function["characteristics"] == []
    assert function["classification"] == "CC"
    assert function["specification"] == "Historic specification"
