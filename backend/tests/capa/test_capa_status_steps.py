"""available_steps + _STATUS_ORDER mapping tests (US-E2E-01.3)."""
import uuid
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from app.core.deps import get_current_user, get_db, get_request_scope
from app.main import app
from app.models.capa import CAPAEightD
from app.models.role import RolePermission
from app.services.capa_draft_service import _STATUS_ORDER
from tests.conftest import _scope_for

pytestmark = pytest.mark.requires_db


@pytest.fixture
async def capa_client(db, admin_user, default_factory):
    """Copied from test_capa_verification_api.py:23 (capa_client is not in conftest, so this file brings its own)."""
    for mod, lvl in [("capa", 5), ("fmea", 5)]:
        existing = await db.execute(select(RolePermission).where(
            RolePermission.role_id == admin_user.role_id, RolePermission.module == mod))
        if existing.scalar_one_or_none() is None:
            db.add(RolePermission(role_id=admin_user.role_id, module=mod, permission_level=lvl))
    await db.flush()
    scope = _scope_for(admin_user, default_factory, accessible_factory_ids=None)
    app.dependency_overrides[get_current_user] = lambda: admin_user
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_request_scope] = lambda: scope
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def test_status_order_contains_new_states_in_correct_sequence():
    """Structural test: _STATUS_ORDER is defined in capa_draft_service.py:43 but referenced nowhere in the repo
    (the draft route uses the local _STATUS_TO_STEP :345). This test only checks structural consistency, not draft behavior——
    behavior is covered by test_available_steps_empty_for_shell_states."""
    order = {s: i for i, s in enumerate(_STATUS_ORDER)}
    assert order["D7_PREVENTION"] < order["D7_COMPLETED"]
    assert order["D7_COMPLETED"] < order["D8_GATE_PENDING"]
    assert order["D8_GATE_PENDING"] < order["D8_APPROVAL_PENDING"]
    assert order["D8_APPROVAL_PENDING"] < order["D8_CLOSURE"]


def test_status_order_includes_all_new_states():
    """Structural: _STATUS_ORDER contains the 3 new states (structural consistency, not behavior-driven)."""
    assert "D7_COMPLETED" in _STATUS_ORDER
    assert "D8_GATE_PENDING" in _STATUS_ORDER
    assert "D8_APPROVAL_PENDING" in _STATUS_ORDER


@pytest.mark.asyncio
async def test_available_steps_empty_for_shell_states(capa_client, db, default_factory, admin_user):
    """D7_COMPLETED/D8_GATE_PENDING/D8_APPROVAL_PENDING → available_steps: [].
    The endpoint is GET /api/capa/{report_id}/draft/capabilities (capa.py:530)."""
    for status in ("D7_COMPLETED", "D8_GATE_PENDING", "D8_APPROVAL_PENDING"):
        capa = CAPAEightD(
            report_id=uuid.uuid4(), document_no=f"8D-STEPS-{uuid.uuid4().hex[:6]}",
            title="t", product_line_code="DC-DC-100", factory_id=default_factory.id,
            created_by=admin_user.user_id, status=status, d5_correction="x",
        )
        db.add(capa); await db.flush()
        resp = await capa_client.get(f"/api/capa/{capa.report_id}/draft/capabilities")
        assert resp.status_code == 200, resp.text
        assert resp.json()["available_steps"] == [], f"{status} should have no editable steps"
