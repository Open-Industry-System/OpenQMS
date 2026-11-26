import uuid
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.deps import get_current_user, get_db, get_request_scope
from app.main import app
from app.models.capa import CAPAEightD, CapaPptExport
from app.models.role import RolePermission
from app.services.agent import provider_adapter
from tests.conftest import _scope_for

pytestmark = pytest.mark.requires_db


@pytest.fixture(autouse=True)
def _no_llm_for_ppt_export(monkeypatch):
    """Keep the test deterministic: force LLM not configured so the review takes the skipped branch."""
    async def _raise(*args, **kwargs):
        raise provider_adapter.ProviderNotConfiguredError("LLM not configured")
    monkeypatch.setattr(provider_adapter, "build_client", _raise)


async def _seed_perm(db, role_id, mod, lvl):
    """Upsert role permission level(overrides the existing one to test viewer=1 blocked / engineer=2 allowed)."""
    existing = (await db.execute(select(RolePermission).where(
        RolePermission.role_id == role_id, RolePermission.module == mod))).scalar_one_or_none()
    if existing is None:
        db.add(RolePermission(role_id=role_id, module=mod, permission_level=lvl))
    else:
        existing.permission_level = lvl
    await db.flush()


@pytest.fixture
async def qe_client(db, admin_user, default_factory):
    # engineer (L2) equivalent: admin with seeded capa=2 simulates the engineer permission
    await _seed_perm(db, admin_user.role_id, "capa", 2)
    scope = _scope_for(admin_user, default_factory, accessible_factory_ids=None)
    app.dependency_overrides[get_current_user] = lambda: admin_user
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_request_scope] = lambda: scope
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _make_closed_capa(db, factory_id, user_id, status="D8_CLOSURE"):
    capa = CAPAEightD(
        report_id=uuid.uuid4(), document_no="8D-API-001", title="t",
        product_line_code="DC-DC-100", factory_id=factory_id, created_by=user_id,
        status=status, d1_team=[{"name": "J. Smith", "role": "Owner"}],
        d2_description="d2", d3_interim="d3", d4_root_cause="d4", d5_correction="d5",
        d6_verification="d6", d7_prevention="d7", d8_closure="c",
    )
    db.add(capa)
    await db.flush()
    return capa


async def test_generate_ppt_d8_closure(qe_client, db, admin_user, default_factory):
    capa = await _make_closed_capa(db, default_factory.id, admin_user.user_id)
    r = await qe_client.post(f"/api/capa/{capa.report_id}/ppt-export")
    assert r.status_code == 200
    assert "presentationml.presentation" in r.headers.get("content-type", "")
    assert r.headers.get("x-ppt-review-status") == "skipped"  # LLM not configured
    assert r.headers.get("x-ppt-export-id") is not None
    # export record stored
    export_id = r.headers["x-ppt-export-id"]
    rec = (await db.execute(select(CapaPptExport).where(CapaPptExport.export_id == uuid.UUID(export_id)))).scalar_one()
    assert rec.review_status == "skipped"


async def test_generate_ppt_archived_allowed(qe_client, db, admin_user, default_factory):
    capa = await _make_closed_capa(db, default_factory.id, admin_user.user_id, status="ARCHIVED")
    r = await qe_client.post(f"/api/capa/{capa.report_id}/ppt-export")
    assert r.status_code == 200


async def test_incomplete_capa_returns_needs_review(qe_client, db, admin_user, default_factory):
    """Incomplete structure/data (D1 empty) -> needs_review + the report exposes the issue; the frontend can read review_report (§92 incomplete content)."""
    capa = await _make_closed_capa(db, default_factory.id, admin_user.user_id)
    capa.d1_team = []  # D1 empty
    await db.flush()
    r = await qe_client.post(f"/api/capa/{capa.report_id}/ppt-export")
    assert r.status_code == 200
    assert r.headers.get("x-ppt-review-status") == "needs_review"
    export_id = r.headers["x-ppt-export-id"]
    # GET review_report read back contains the D1 issue
    r2 = await qe_client.get(f"/api/capa/{capa.report_id}/ppt-exports/{export_id}")
    assert r2.status_code == 200
    report = r2.json()["review_report"]
    assert report is not None and any("D1" in i for i in report["issues"])


async def test_generate_ppt_not_closed_400(qe_client, db, admin_user, default_factory):
    capa = await _make_closed_capa(db, default_factory.id, admin_user.user_id, status="D7_PREVENTION")
    r = await qe_client.post(f"/api/capa/{capa.report_id}/ppt-export")
    assert r.status_code == 400


@pytest.fixture
async def viewer_client(db, admin_user, default_factory):
    """viewer (capa=1=VIEW) → cannot generate a PPT."""
    await _seed_perm(db, admin_user.role_id, "capa", 1)  # VIEW
    scope = _scope_for(admin_user, default_factory, accessible_factory_ids=None)
    app.dependency_overrides[get_current_user] = lambda: admin_user
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_request_scope] = lambda: scope
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def test_viewer_cannot_generate_ppt(viewer_client, db, admin_user, default_factory):
    capa = await _make_closed_capa(db, default_factory.id, admin_user.user_id)
    r = await viewer_client.post(f"/api/capa/{capa.report_id}/ppt-export")
    assert r.status_code == 403


async def test_get_export_detail(qe_client, db, admin_user, default_factory):
    capa = await _make_closed_capa(db, default_factory.id, admin_user.user_id)
    r = await qe_client.post(f"/api/capa/{capa.report_id}/ppt-export")
    export_id = r.headers["x-ppt-export-id"]
    r2 = await qe_client.get(f"/api/capa/{capa.report_id}/ppt-exports/{export_id}")
    assert r2.status_code == 200
    assert r2.json()["export_id"] == export_id


@pytest.fixture
async def no_capa_perm_client(db, admin_user, default_factory):
    """The role has factory access but CAPA module permission 0 (NONE) -> reading the export must be 403."""
    await _seed_perm(db, admin_user.role_id, "capa", 0)  # NONE
    scope = _scope_for(admin_user, default_factory, accessible_factory_ids=None)
    app.dependency_overrides[get_current_user] = lambda: admin_user
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_request_scope] = lambda: scope
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def test_get_export_requires_capa_view(db, admin_user, default_factory):
    """get_ppt_export must check the CAPA module VIEW permission (like its sibling GET endpoints), not only factory access."""
    capa = await _make_closed_capa(db, default_factory.id, admin_user.user_id)
    # 1. create an export record with CREATE permission
    await _seed_perm(db, admin_user.role_id, "capa", 2)
    scope = _scope_for(admin_user, default_factory, accessible_factory_ids=None)
    app.dependency_overrides[get_current_user] = lambda: admin_user
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_request_scope] = lambda: scope
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        gen = await ac.post(f"/api/capa/{capa.report_id}/ppt-export")
        assert gen.status_code == 200
        export_id = gen.headers["x-ppt-export-id"]
    # 2. read again after downgrading to NONE -> must be 403
    await _seed_perm(db, admin_user.role_id, "capa", 0)
    transport2 = ASGITransport(app=app)
    async with AsyncClient(transport=transport2, base_url="http://test") as ac2:
        r = await ac2.get(f"/api/capa/{capa.report_id}/ppt-exports/{export_id}")
    assert r.status_code == 403
    app.dependency_overrides.clear()


async def test_generate_ppt_llm_runtime_error_returns_500(db, admin_user, default_factory, monkeypatch):
    """LLM LLM runtime error (review loop error, not "not configured") -> 500 (story §92 FAILED), no 200/needs_review, no export stored."""
    # build_client returns a fake client (no ProviderNotConfigured) -> takes the LLM review path
    async def _build(*a, **kw):
        return object()
    monkeypatch.setattr(provider_adapter, "build_client", _build)
    async def _boom(*a, **kw):
        raise RuntimeError("llm timeout")
    monkeypatch.setattr(provider_adapter, "complete_json", _boom)

    await _seed_perm(db, admin_user.role_id, "capa", 2)
    scope = _scope_for(admin_user, default_factory, accessible_factory_ids=None)
    app.dependency_overrides[get_current_user] = lambda: admin_user
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_request_scope] = lambda: scope
    capa = await _make_closed_capa(db, default_factory.id, admin_user.user_id)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r = await ac.post(f"/api/capa/{capa.report_id}/ppt-export")
    assert r.status_code == 500
    # failures must not store an export record
    rows = (await db.execute(select(CapaPptExport).where(CapaPptExport.capa_id == capa.report_id))).scalars().all()
    assert rows == []
    app.dependency_overrides.clear()
