"""Edge-based advance permission tests (US-E2E-01.3): APPROVE edges vs EDIT edges.

Permission levels use PermissionLevel values: NONE=0/VIEW=1/CREATE=2/EDIT=3/APPROVE=4/ADMIN=5.
- field_qe behaves like ≡ capa=EDIT(3)
- manager behaves like ≡ capa=APPROVE(4)

Reuses the low_perm_client_builder fixture of test_capa_verification_api.py:97 (factory: AsyncClient with the given capa permission level).
That fixture is defined in test_capa_verification_api.py -- but pytest fixtures are not shared across files,
so low_perm_client_builder is copied into this file (or moved to conftest.py). This plan copies it (minimal change).
"""
import uuid
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from app.core.deps import get_current_user, get_db, get_request_scope
from app.main import app
from app.models.capa import CAPAEightD
from app.models.role import RolePermission
from tests.conftest import _scope_for
from tests.capa.outcome_review_support import review_expectation, prepare_decision_material

pytestmark = pytest.mark.requires_db


async def _make_capa(db, factory_id, user_id, status):
    capa = CAPAEightD(
        report_id=uuid.uuid4(), document_no=f"8D-PERM-{uuid.uuid4().hex[:6]}",
        title="t", product_line_code="DC-DC-100", factory_id=factory_id,
        created_by=user_id, status=status, d5_correction="ActionA",
        d6_verification="Verifiziert", d7_prevention="Prevention",
    )
    db.add(capa); await db.flush()
    return capa


@pytest.fixture
async def perm_client_builder(db, admin_user, default_factory):
    """Factory: build an AsyncClient with the given capa permission level (copied from test_capa_verification_api.py:97)."""
    async def _build(capa_level: int):
        existing = (await db.execute(select(RolePermission).where(
            RolePermission.role_id == admin_user.role_id, RolePermission.module == "capa"))).scalar_one_or_none()
        if existing is None:
            db.add(RolePermission(role_id=admin_user.role_id, module="capa", permission_level=capa_level))
        else:
            existing.permission_level = capa_level
        await db.flush()
        scope = _scope_for(admin_user, default_factory, accessible_factory_ids=None)
        app.dependency_overrides[get_current_user] = lambda: admin_user
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_request_scope] = lambda: scope
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    yield _build
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_field_qe_can_advance_d7_to_d7_completed(perm_client_builder, db, default_factory, admin_user):
    """D7_PREVENTION→D7_COMPLETED is an EDIT edge; EDIT(3) can advance (no 403).
    Note: D7->D7_COMPLETED needs complete node actions; unhandled -> 400 still counts as permitted (not 403)."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, "D7_PREVENTION")
    ac = await perm_client_builder(capa_level=3)  # EDIT
    async with ac:
        resp = await ac.post(f"/api/capa/{capa.report_id}/advance",
                             json={"target_state": "D7_COMPLETED"})
    assert resp.status_code != 403  # permitted (a 400 gate block still passes the permission check)


@pytest.mark.asyncio
async def test_field_qe_cannot_approve_d8_closure(perm_client_builder, db, default_factory, admin_user):
    """D8_APPROVAL_PENDING→D8_CLOSURE is an APPROVE edge; EDIT(3) -> 403."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, "D8_APPROVAL_PENDING")
    ac = await perm_client_builder(capa_level=3)  # EDIT
    async with ac:
        resp = await ac.post(f"/api/capa/{capa.report_id}/advance",
                             json={"target_state": "D8_CLOSURE"})
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_field_qe_cannot_reject(perm_client_builder, db, default_factory, admin_user):
    """D8_APPROVAL_PENDING→D7_PREVENTION(reject) is an APPROVE edge; EDIT(3) -> 403."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, "D8_APPROVAL_PENDING")
    ac = await perm_client_builder(capa_level=3)  # EDIT
    async with ac:
        resp = await ac.post(f"/api/capa/{capa.report_id}/advance",
                             json={"target_state": "D7_PREVENTION", "reject_reason": "x"})
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_field_qe_cannot_archive(perm_client_builder, db, default_factory, admin_user):
    """D8_CLOSURE→ARCHIVED(archive) is an APPROVE edge; EDIT(3) -> 403."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, "D8_CLOSURE")
    ac = await perm_client_builder(capa_level=3)  # EDIT
    async with ac:
        resp = await ac.post(f"/api/capa/{capa.report_id}/advance", json={})
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_manager_can_approve_d8_closure(
    perm_client_builder, db, default_factory, admin_user, monkeypatch
):
    """APPROVE(4) can advance D8_APPROVAL_PENDING->D8_CLOSURE."""
    from app.services.agent.provider_adapter import ProviderClient

    async def _ok_client(db_):
        return ProviderClient(provider="openai", client=object(), model="test-model")

    async def _ok_json(pc, prompt, schema):
        return {
            "lesson_summary": "Permission test captured summary",
            "tags": ["permission", "closure", "capture"],
        }

    monkeypatch.setattr("app.services.agent.provider_adapter.build_client", _ok_client)
    monkeypatch.setattr("app.services.agent.provider_adapter.complete_json", _ok_json)

    capa = await _make_capa(db, default_factory.id, admin_user.user_id, "D8_APPROVAL_PENDING")
    ac = await perm_client_builder(capa_level=4)  # APPROVE
    await prepare_decision_material(db, capa, admin_user.user_id)
    async with ac:
        resp = await ac.post(f"/api/capa/{capa.report_id}/advance",
                             json={"target_state": "D8_CLOSURE", **await review_expectation(db, capa)})
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_manager_can_archive(perm_client_builder, db, default_factory, admin_user):
    """APPROVE(4) can archive (D8_CLOSURE->ARCHIVED, target_state=None linear)."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, "D8_CLOSURE")
    ac = await perm_client_builder(capa_level=4)  # APPROVE
    async with ac:
        resp = await ac.post(f"/api/capa/{capa.report_id}/advance", json={})
    assert resp.status_code == 200
