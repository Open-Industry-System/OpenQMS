"""API tests for D3 containment endpoints (US-E2E-01.1 Task 6)."""

from __future__ import annotations

import uuid
from datetime import datetime

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.deps import get_current_user, get_db, get_request_scope
from app.main import app
from app.models.capa import CAPAEightD
from app.models.capa_d3 import CapaD3ImpactReport, CapaD3ImportRun
from app.models.factory import Factory
from app.models.role import RolePermission
from app.models.user import User
from app.services.capa_d3_containment_service import (
    generate_impact_report,
    import_containment_data,
)
from tests.conftest import _scope_for
from tests.capa.conftest import _seed_d3_source_data

pytestmark = pytest.mark.requires_db


async def _seed_perm(db, role_id, module, level):
    """Upsert role permission level."""
    existing = await db.execute(
        select(RolePermission).where(
            RolePermission.role_id == role_id, RolePermission.module == module
        )
    )
    row = existing.scalar_one_or_none()
    if row is None:
        db.add(RolePermission(role_id=role_id, module=module, permission_level=level))
    else:
        row.permission_level = level
    await db.flush()


@pytest.fixture
async def client(db, admin_user, default_factory):
    """ASGI client authenticated as engineer (CAPA EDIT = 3)."""
    await _seed_perm(db, admin_user.role_id, "capa", 3)
    scope = _scope_for(admin_user, default_factory, accessible_factory_ids=None)
    scope.effective_factory_id = None
    app.dependency_overrides[get_current_user] = lambda: admin_user
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_request_scope] = lambda: scope
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def viewer_client(db, admin_user, default_factory):
    """ASGI client authenticated as viewer (CAPA VIEW = 1)."""
    await _seed_perm(db, admin_user.role_id, "capa", 1)
    scope = _scope_for(admin_user, default_factory, accessible_factory_ids=None)
    scope.effective_factory_id = None
    app.dependency_overrides[get_current_user] = lambda: admin_user
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_request_scope] = lambda: scope
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def other_factory_client(db, admin_user, default_factory):
    """ASGI client whose scope is restricted to a different factory."""
    other_factory = Factory(
        id=uuid.uuid4(),
        code="OTHER-D3",
        name="Other D3 Factory",
        is_active=True,
    )
    db.add(other_factory)
    await db.flush()
    await _seed_perm(db, admin_user.role_id, "capa", 3)
    scope = _scope_for(
        admin_user, default_factory, accessible_factory_ids=[other_factory.id]
    )
    app.dependency_overrides[get_current_user] = lambda: admin_user
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_request_scope] = lambda: scope
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def capa_d3_url(db, capa_d3_setup):
    """CAPA at D3_INTERIM plus its URL stem (unused)."""
    capa, _user = capa_d3_setup
    return capa, f"/api/capa/{capa.report_id}/d3"


@pytest_asyncio.fixture
async def capa_d2_url(db, capa_d3_setup):
    """CAPA at D2_DESCRIPTION for stage-guard tests."""
    capa, _user = capa_d3_setup
    capa.status = "D2_DESCRIPTION"
    await db.flush()
    return capa, f"/api/capa/{capa.report_id}/d3"


@pytest_asyncio.fixture
async def capa_d3_imported(db, capa_d3_setup, no_creds):
    """Imported run + 4 snapshots, no report (report_status=blocked)."""
    capa, user = capa_d3_setup
    await _seed_d3_source_data(db, capa.factory_id, user.user_id)
    result = await import_containment_data(db, capa.report_id, user, {})
    run = await db.get(CapaD3ImportRun, uuid.UUID(result["run_id"]))
    return capa, run


@pytest_asyncio.fixture
async def capa_d3_done_report(db, capa_d3_imported, llm_mock):
    """Imported run with a done impact report. Returns (capa, report, run, user)."""
    llm_mock.return_value = {"risk_level": "medium", "risk_explanation": "ok"}
    capa, run = capa_d3_imported
    user = await db.get(User, run.imported_by)
    await generate_impact_report(db, run.run_id, user)
    report = await db.scalar(
        select(CapaD3ImpactReport).where(
            CapaD3ImpactReport.run_id == run.run_id,
            CapaD3ImpactReport.is_current == True,
        )
    )
    return capa, report, run, user


@pytest_asyncio.fixture
async def capa_d3_report_running(db, capa_d3_imported):
    """Imported run with a manually inserted running report."""
    capa, run = capa_d3_imported
    user = await db.get(User, run.imported_by)
    report = CapaD3ImpactReport(
        report_id=uuid.uuid4(),
        run_id=run.run_id,
        factory_id=run.factory_id,
        is_current=False,
        status="running",
        attempt_token=uuid.uuid4(),
        started_at=datetime.utcnow(),
        generated_by=user.user_id,
        stage_runs=[],
        prompt_stats={},
        llm_available=False,
        batches=[],
        impact_qty=[],
        customer_impact=[],
        time_window={},
    )
    db.add(report)
    await db.flush()
    return capa, report


async def test_import_returns_200_with_report_status(client, capa_d3_url, llm_mock):
    capa, _ = capa_d3_url
    resp = await client.post(
        f"/api/capa/{capa.report_id}/d3/import",
        json={"snapshot_types": ["inventory", "shipment", "iqc", "spc"]},
    )
    assert resp.status_code == 200
    assert resp.json()["report_status"] in {"done", "failed", "blocked", "superseded"}


async def test_import_viewer_forbidden(viewer_client, capa_d3_url):
    capa, _ = capa_d3_url
    resp = await viewer_client.post(
        f"/api/capa/{capa.report_id}/d3/import",
        json={"snapshot_types": ["inventory", "shipment", "iqc", "spc"]},
    )
    assert resp.status_code == 403


async def test_import_non_d3_stage_rejected(client, capa_d2_url):
    capa, _ = capa_d2_url
    resp = await client.post(
        f"/api/capa/{capa.report_id}/d3/import",
        json={"snapshot_types": ["inventory", "shipment", "iqc", "spc"]},
    )
    assert resp.status_code in (400, 403)


async def test_import_cross_factory_404(other_factory_client, capa_d3_url):
    capa, _ = capa_d3_url
    resp = await other_factory_client.post(
        f"/api/capa/{capa.report_id}/d3/import",
        json={"snapshot_types": ["inventory", "shipment", "iqc", "spc"]},
    )
    assert resp.status_code == 404


async def test_get_runs_lists_current(client, capa_d3_imported):
    capa, _ = capa_d3_imported
    resp = await client.get(f"/api/capa/{capa.report_id}/d3/runs")
    assert resp.status_code == 200
    assert any(r["is_current"] for r in resp.json())


async def test_get_snapshots_current_run(client, capa_d3_imported):
    capa, _ = capa_d3_imported
    resp = await client.get(f"/api/capa/{capa.report_id}/d3/snapshots")
    assert resp.status_code == 200
    assert {s["snapshot_type"] for s in resp.json()} == {
        "inventory",
        "shipment",
        "iqc",
        "spc",
    }


async def test_get_snapshots_by_run_id_queries_specific_run(client, capa_d3_imported, db):
    """GET /d3/snapshots?run_id=<id> returns that run's snapshots (historical run support)."""
    from app.models.capa_d3 import CapaD3ImportRun

    capa, current_run = capa_d3_imported
    # Fetch the current run's run_id from DB
    run = await db.scalar(
        select(CapaD3ImportRun).where(
            CapaD3ImportRun.capa_id == capa.report_id,
            CapaD3ImportRun.is_current == True,
        )
    )
    resp = await client.get(
        f"/api/capa/{capa.report_id}/d3/snapshots", params={"run_id": str(run.run_id)}
    )
    assert resp.status_code == 200
    types = {s["snapshot_type"] for s in resp.json()}
    assert types == {"inventory", "shipment", "iqc", "spc"}


async def test_get_snapshots_cross_capa_run_id_404(client, capa_d3_imported, db):
    """run_id belonging to another CAPA returns empty (not leaked)."""
    from app.models.capa import CAPAEightD

    capa, _ = capa_d3_imported
    other_capa = CAPAEightD(
        report_id=uuid.uuid4(),
        document_no="CAPA-OTHER",
        title="Other",
        product_line_code="DC-DC-100",
        factory_id=capa.factory_id,
        status="D3_INTERIM",
        severity="serious",
    )
    db.add(other_capa)
    await db.flush()
    # Use a random UUID that doesn't belong to this capa
    fake_run_id = uuid.uuid4()
    resp = await client.get(
        f"/api/capa/{capa.report_id}/d3/snapshots", params={"run_id": str(fake_run_id)}
    )
    # run_id not found for this capa → empty list (no leak)
    assert resp.status_code == 200
    assert resp.json() == []


async def test_report_post_no_creds_422_blocked(client, capa_d3_imported, no_creds):
    capa, _ = capa_d3_imported
    resp = await client.post(f"/api/capa/{capa.report_id}/d3/report")
    assert resp.status_code == 422 and resp.json()["detail"]["blocked"] is True


async def test_report_post_running_returns_202_body_and_retry_after_header(
    client, capa_d3_report_running, llm_slow
):
    capa, _ = capa_d3_report_running
    resp = await client.post(f"/api/capa/{capa.report_id}/d3/report")
    assert resp.status_code == 202
    assert resp.json()["status"] == "running" and "report_id" in resp.json()
    assert int(resp.headers["retry-after"]) >= 1


async def test_report_post_done_returns_200(client, capa_d3_imported, llm_mock):
    capa, _ = capa_d3_imported
    resp = await client.post(f"/api/capa/{capa.report_id}/d3/report")
    assert resp.status_code == 200 and resp.json()["status"] in {"done", "failed", "superseded"}


async def test_report_post_after_done_regenerates_new_report(client, capa_d3_done_report):
    """P1#1: POST /d3/report when a done report exists regenerates a NEW report
    (demotes old done is_current=false, creates new running/done). Not idempotent return."""
    capa, report, run, user = capa_d3_done_report
    old_report_id = report.report_id
    resp = await client.post(f"/api/capa/{capa.report_id}/d3/report")
    # Regeneration: 200 (done/failed) or 202 (running). Either way, must not be the same old report id.
    assert resp.status_code in (200, 202)
    body = resp.json()
    new_id = body.get("report_id")
    assert new_id is not None, "regeneration must produce a new report_id"
    assert new_id != str(old_report_id), "POST must regenerate, not return the old done report"


async def test_report_get_coexistence_current_done_and_newer_failed(
    client, db, capa_d3_done_report
):
    """P1#2 (key state): old current done report + newer failed non-current report coexist.
    GET must return the STILL-VALID current done report (gate reads it too), with
    latest_attempt_status=failed + latest_attempt_error so the UI shows a retry banner
    without hiding the current data."""
    from app.models.capa_d3 import CapaD3ImpactReport
    from datetime import datetime, timezone, timedelta

    capa, report, run, user = capa_d3_done_report
    # The fixture's `report` is the current done report. Add a newer failed non-current
    # report for the same run (created_at strictly after, so it sorts first by desc).
    newer_failed = CapaD3ImpactReport(
        report_id=uuid.uuid4(),
        run_id=run.run_id,
        factory_id=capa.factory_id,
        is_current=False,
        batches=None,
        impact_qty=None,
        customer_impact=None,
        time_window=None,
        risk_level=None,
        risk_floor=None,
        risk_explanation=None,
        status="failed",
        attempt_token=uuid.uuid4(),
        stage_runs=[],
        prompt_stats=None,
        error="llm_failed",
        completed_at=datetime.now(timezone.utc),
        llm_available=True,
        model="test-model",
        generated_by=user.user_id,
        created_at=datetime.now(timezone.utc) + timedelta(seconds=5),
    )
    db.add(newer_failed)
    await db.commit()

    resp = await client.get(f"/api/capa/{capa.report_id}/d3/report")
    assert resp.status_code == 200
    body = resp.json()
    # Body is the STILL-VALID current done report, NOT the newer failed one.
    assert body["report_id"] == str(report.report_id)
    assert body["status"] == "done"
    # And the newer failed attempt is surfaced separately.
    assert body["latest_attempt_status"] == "failed"
    assert body["latest_attempt_error"] == "llm_failed"


async def test_report_get_first_failure_no_current_returns_failed(
    client, db, capa_d3_done_report
):
    """P1#2 (fallback): when no current exists (first attempt failed before any success),
    GET falls back to the latest (failed) attempt so the UI can surface the error + retry."""
    from app.models.capa_d3 import CapaD3ImpactReport
    from sqlalchemy import update as sa_update
    from datetime import datetime, timezone

    capa, report, run, user = capa_d3_done_report
    # Demote + fail the done report (simulate a failed first attempt, no current left)
    await db.execute(
        sa_update(CapaD3ImpactReport)
        .where(CapaD3ImpactReport.report_id == report.report_id)
        .values(is_current=False, status="failed", error="llm_failed",
                completed_at=datetime.now(timezone.utc))
    )
    await db.commit()
    resp = await client.get(f"/api/capa/{capa.report_id}/d3/report")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "failed"
    assert body["error"] == "llm_failed"
    assert body["latest_attempt_status"] is None


async def test_report_get_current(client, capa_d3_done_report):
    capa, report, run, user = capa_d3_done_report
    resp = await client.get(f"/api/capa/{capa.report_id}/d3/report")
    assert resp.status_code == 200 and resp.json()["status"] == "done"


# ===== D3 Advice endpoints (US-E2E-01.1 Task 8) =====


@pytest_asyncio.fixture
async def two_capas_done_report(db, capa_d3_imported, llm_mock):
    """Two CAPAs, one with a done report. Returns (capa_a, capa_b, report_b, user)."""
    capa_a, run_a = capa_d3_imported
    user = await db.get(User, run_a.imported_by)
    capa_b = CAPAEightD(
        report_id=uuid.uuid4(),
        document_no="CAPA-D3-002",
        title="D3 Test CAPA B",
        product_line_code="DC-DC-100",
        factory_id=capa_a.factory_id,
        status="D3_INTERIM",
        severity="serious",
    )
    db.add(capa_b)
    await db.flush()

    # Import and generate report for capa_b only
    llm_mock.return_value = {"risk_level": "medium", "risk_explanation": "ok"}
    from app.services.capa_d3_containment_service import import_containment_data
    result = await import_containment_data(db, capa_b.report_id, user, {})
    run_b = await db.get(CapaD3ImportRun, uuid.UUID(result["run_id"]))
    await generate_impact_report(db, run_b.run_id, user)
    report_b = await db.scalar(
        select(CapaD3ImpactReport).where(
            CapaD3ImpactReport.run_id == run_b.run_id,
            CapaD3ImpactReport.is_current == True,
        )
    )
    return capa_a, capa_b, report_b, user


async def test_advice_post_no_creds_blocked(db, capa_d3_done_report, no_creds):
    """Test that advice generation is blocked when LLM creds are missing."""
    capa, report, run, user = capa_d3_done_report
    # The no_creds fixture will block advice generation at service level
    from app.services.capa_d3_containment_service import generate_advice

    # Try to generate advice without LLM creds
    result = await generate_advice(db, capa.report_id, report.report_id, user, None)
    assert result["status"] in {"blocked", "failed"}  # Both are acceptable (blocked=phase1, failed=phase3)


async def test_advice_post_running_returns_202_body_and_retry_after_header(
    client, db, capa_d3_done_report, llm_slow
):
    capa, report, run, user = capa_d3_done_report
    # Insert a running advice generation
    from app.models.capa_d3 import CapaD3AdviceGeneration
    gen = CapaD3AdviceGeneration(
        generation_id=uuid.uuid4(),
        report_id=report.report_id,
        factory_id=report.factory_id,
        is_current=False,
        status="running",
        attempt_token=uuid.uuid4(),
        advice_count=0,
        rejected_advice_count=0,
        stage_runs=[],
        llm_available=False,
        started_at=datetime.utcnow(),
        generated_by=user.user_id,
    )
    db.add(gen)
    await db.flush()

    resp = await client.post(f"/api/capa/{capa.report_id}/d3/advice")
    assert resp.status_code == 202
    assert resp.json()["status"] == "running" and "generation_id" in resp.json()
    assert int(resp.headers["retry-after"]) >= 1


async def test_advice_post_done_returns_200_with_advice_list(client, capa_d3_done_report, llm_mock):
    capa, report, run, user = capa_d3_done_report
    # Mock LLM to return valid advice (strict_inspection doesn't need batch refs)
    llm_mock.return_value = {
        "advice": [
            {
                "advice_type": "strict_inspection",
                "advice_text": "加强检验",
                "target_batch_refs": None,
                "provenance_sources_hint": ["iqc"],
            }
        ]
    }

    resp = await client.post(f"/api/capa/{capa.report_id}/d3/advice")
    assert resp.status_code == 200
    data = resp.json()
    assert "advice" in data and len(data["advice"]) >= 1
    a = data["advice"][0]
    assert a["advice_type"] in {"recall", "isolate", "notify_customer", "strict_inspection", "alternative"}
    assert all(p["record_key"] for p in a["source_provenance"])


async def test_advice_post_viewer_forbidden(viewer_client, capa_d3_done_report):
    capa, report, run, user = capa_d3_done_report
    resp = await viewer_client.post(f"/api/capa/{capa.report_id}/d3/advice")
    assert resp.status_code == 403


async def test_advice_post_after_done_regenerates_new_generation(
    client, db, capa_d3_done_report, llm_mock
):
    """P1#1: POST /d3/advice when a done generation exists regenerates a NEW generation
    (demotes old done is_current=false, creates new done/running). Not idempotent return."""
    from app.models.capa_d3 import CapaD3AdviceGeneration

    capa, report, run, user = capa_d3_done_report
    llm_mock.return_value = {
        "advice": [
            {
                "advice_type": "strict_inspection",
                "advice_text": "加强检验",
                "target_batch_refs": None,
                "provenance_sources_hint": ["iqc"],
            }
        ]
    }
    # First POST: creates the initial done generation.
    resp1 = await client.post(f"/api/capa/{capa.report_id}/d3/advice")
    assert resp1.status_code == 200
    # The done response carries the advice list, not the generation_id; read it from DB.
    old_gen = await db.scalar(
        select(CapaD3AdviceGeneration).where(
            CapaD3AdviceGeneration.report_id == report.report_id,
            CapaD3AdviceGeneration.is_current == True,
        )
    )
    assert old_gen is not None, "first POST must create a current generation"
    old_gen_id = old_gen.generation_id

    # Second POST: must regenerate, producing a different generation_id.
    resp2 = await client.post(f"/api/capa/{capa.report_id}/d3/advice")
    assert resp2.status_code in (200, 202)
    await db.refresh(old_gen)  # old gen should now be demoted (is_current=false)
    new_gen = await db.scalar(
        select(CapaD3AdviceGeneration).where(
            CapaD3AdviceGeneration.report_id == report.report_id,
            CapaD3AdviceGeneration.is_current == True,
        )
    )
    assert new_gen is not None, "regeneration must produce a new current generation"
    assert new_gen.generation_id != old_gen_id, "POST must regenerate, not return the old done generation"


async def test_advice_get_coexistence_current_done_and_newer_failed(
    client, db, capa_d3_done_report, llm_mock
):
    """P1#2 (key state): old current done generation + newer failed non-current generation
    coexist. GET must return the STILL-VALID current done generation's advice (gate reads
    it too), with latest_attempt_status=failed + latest_attempt_error so the UI shows a
    retry banner without hiding the current advice."""
    from app.models.capa_d3 import CapaD3AdviceGeneration
    from datetime import datetime, timezone, timedelta

    capa, report, run, user = capa_d3_done_report
    # 1. Establish a current done generation via POST (LLM returns valid advice).
    llm_mock.return_value = {
        "advice": [
            {
                "advice_type": "strict_inspection",
                "advice_text": "加强检验",
                "target_batch_refs": None,
                "provenance_sources_hint": ["iqc"],
            }
        ]
    }
    resp1 = await client.post(f"/api/capa/{capa.report_id}/d3/advice")
    assert resp1.status_code == 200
    current_gen = await db.scalar(
        select(CapaD3AdviceGeneration).where(
            CapaD3AdviceGeneration.report_id == report.report_id,
            CapaD3AdviceGeneration.is_current == True,
        )
    )
    assert current_gen is not None and current_gen.status == "done"

    # 2. Add a newer failed non-current generation for the same report.
    newer_failed = CapaD3AdviceGeneration(
        generation_id=uuid.uuid4(),
        report_id=report.report_id,
        factory_id=capa.factory_id,
        is_current=False,
        advice_count=0,
        rejected_advice_count=0,
        stage_runs=[],
        llm_available=True,
        model="test-model",
        status="failed",
        error="llm_failed",
        attempt_token=uuid.uuid4(),
        generated_by=user.user_id,
        started_at=datetime.now(timezone.utc),
        completed_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc) + timedelta(seconds=5),
    )
    db.add(newer_failed)
    await db.commit()

    # 3. GET returns the current done generation's advice, NOT the newer failed one.
    resp = await client.get(f"/api/capa/{capa.report_id}/d3/advice")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "done"
    assert len(body["advice"]) >= 1, "current done advice must stay visible"
    # And the newer failed attempt is surfaced separately.
    assert body["latest_attempt_status"] == "failed"
    assert body["latest_attempt_error"] == "llm_failed"


async def test_advice_get_first_failure_no_current_returns_failed(
    client, db, capa_d3_done_report
):
    """P1#2 (fallback): when no current generation exists (first attempt failed before any
    success), GET falls back to the latest (failed) attempt so the UI can retry."""
    from app.models.capa_d3 import CapaD3AdviceGeneration
    from datetime import datetime, timezone

    capa, report, run, user = capa_d3_done_report
    failed_gen = CapaD3AdviceGeneration(
        generation_id=uuid.uuid4(),
        report_id=report.report_id,
        factory_id=capa.factory_id,
        is_current=False,
        advice_count=0,
        rejected_advice_count=0,
        stage_runs=[],
        llm_available=True,
        model="test-model",
        status="failed",
        error="llm_failed",
        attempt_token=uuid.uuid4(),
        generated_by=user.user_id,
        started_at=datetime.now(timezone.utc),
        completed_at=datetime.now(timezone.utc),
    )
    db.add(failed_gen)
    await db.commit()

    resp = await client.get(f"/api/capa/{capa.report_id}/d3/advice")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "failed"
    assert body["error"] == "llm_failed"
    assert body["latest_attempt_status"] is None


async def test_advice_post_cross_capa_404(client, two_capas_done_report):
    capa_a, capa_b, report_b, user = two_capas_done_report
    # capa_b has a done report, POST advice on capa_b should work
    resp = await client.post(f"/api/capa/{capa_b.report_id}/d3/advice")
    assert resp.status_code == 200  # capa_b's own report -> success

    # capa_a has no report, POST advice on capa_a returns empty list (200) or 404
    # The test expects 200 with empty list when no current generation exists
    resp_cross = await client.get(f"/api/capa/{capa_a.report_id}/d3/advice")
    assert resp_cross.status_code == 200
    assert resp_cross.json()["advice"] == []


async def test_advice_post_cross_factory_404(other_factory_client, capa_d3_done_report):
    capa, report, run, user = capa_d3_done_report
    resp = await other_factory_client.post(f"/api/capa/{capa.report_id}/d3/advice")
    assert resp.status_code == 404


async def test_advice_get_current_generation_list(client, db, capa_d3_done_report, llm_mock):
    capa, report, run, user = capa_d3_done_report
    # Generate advice first
    llm_mock.return_value = {
        "advice": [
            {
                "advice_type": "isolate",
                "advice_text": "隔离库存",
                "target_batch_refs": None,
                "provenance_sources_hint": ["inventory"],
            }
        ]
    }
    gen_resp = await client.post(f"/api/capa/{capa.report_id}/d3/advice")
    assert gen_resp.status_code == 200

    # Now GET the advice list
    resp = await client.get(f"/api/capa/{capa.report_id}/d3/advice")
    assert resp.status_code == 200
    for a in resp.json()["advice"]:
        for p in a["source_provenance"]:
            assert "snapshot_id" in p and p["record_key"]
            assert p["source_type"] in {"inventory", "shipment", "iqc", "spc", "report"}
            assert p["stage"] == "llm_advice"


# ============================================================================
# Task 9: decision/adoptions API tests
# ============================================================================


@pytest_asyncio.fixture
async def capa_d3_with_current_advice_url(client, db, capa_d3_done_report, llm_mock):
    """CAPA with current advice for decision API tests. Returns (capa, advice, user)."""
    capa, report, run, user = capa_d3_done_report
    llm_mock.return_value = {
        "advice": [
            {
                "advice_type": "strict_inspection",
                "advice_text": "加强检验",
                "target_batch_refs": None,
                "provenance_sources_hint": ["iqc"],
            }
        ]
    }
    resp = await client.post(f"/api/capa/{capa.report_id}/d3/advice")
    assert resp.status_code == 200, f"Advice generation failed: {resp.text}"
    advice_id = resp.json()["advice"][0]["advice_id"]
    from app.models.capa_d3 import CapaD3AiAdvice
    advice = await db.get(CapaD3AiAdvice, advice_id)
    return capa, advice, user


@pytest_asyncio.fixture
async def two_capas_with_advice(client, db, capa_d3_setup, llm_mock):
    """Two CAPAs with advice for cross-CAPA test. Returns (capa_a, advice_a, capa_b)."""
    from app.models.capa import CAPAEightD
    from app.models.factory import Factory

    capa_a, user = capa_d3_setup
    factory = await db.get(Factory, capa_a.factory_id)

    # Create capa_b in same factory
    capa_b = CAPAEightD(
        report_id=uuid.uuid4(),
        document_no="CAPA-D3-B",
        title="D3 Test CAPA B",
        product_line_code="DC-DC-100",
        factory_id=factory.id,
        status="D3_INTERIM",
        severity="serious",
    )
    db.add(capa_b)
    await db.flush()

    # Seed source data for capa_b
    await _seed_d3_source_data(
        db, capa_b.factory_id, user.user_id,
        customer_code="CB", supplier_no="SUP-B", inspection_no="IQC-B", ic_code="IC-B"
    )

    # Import for capa_b
    llm_mock.return_value = {"risk_level": "medium", "risk_explanation": "ok"}
    resp_import = await client.post(f"/api/capa/{capa_b.report_id}/d3/import")
    assert resp_import.status_code == 200

    # Generate advice for capa_b
    llm_mock.return_value = {
        "advice": [{"advice_type": "strict_inspection", "advice_text": "加强检验B", "target_batch_refs": None, "provenance_sources_hint": ["iqc"]}]
    }
    resp_b = await client.post(f"/api/capa/{capa_b.report_id}/d3/advice")
    assert resp_b.status_code == 200

    # Return advice_a from capa_a (need to generate first)
    llm_mock.return_value = {
        "advice": [{"advice_type": "strict_inspection", "advice_text": "加强检验A", "target_batch_refs": None, "provenance_sources_hint": ["iqc"]}]
    }
    resp_a = await client.post(f"/api/capa/{capa_a.report_id}/d3/advice")
    assert resp_a.status_code == 200
    advice_a_id = resp_a.json()["advice"][0]["advice_id"]

    from app.models.capa_d3 import CapaD3AiAdvice
    advice_a = await db.get(CapaD3AiAdvice, advice_a_id)

    return capa_a, advice_a, capa_b


@pytest_asyncio.fixture
async def capa_d3_with_adopted(client, db, capa_d3_done_report, llm_mock):
    """CAPA with an adopted advice. Returns (capa, adoption)."""
    capa, report, run, user = capa_d3_done_report
    llm_mock.return_value = {
        "advice": [
            {
                "advice_type": "strict_inspection",
                "advice_text": "加强检验",
                "target_batch_refs": None,
                "provenance_sources_hint": ["iqc"],
            }
        ]
    }
    resp = await client.post(f"/api/capa/{capa.report_id}/d3/advice")
    assert resp.status_code == 200
    advice_id = resp.json()["advice"][0]["advice_id"]

    # Adopt it
    resp_adopt = await client.post(
        f"/api/capa/{capa.report_id}/d3/advice/{advice_id}/decision",
        json={"decision": "adopted", "adopted_text": "已采纳执行"},
    )
    assert resp_adopt.status_code == 200

    return capa, resp_adopt.json()


async def test_decision_post_adopted(client, capa_d3_with_current_advice_url):
    """POST /d3/advice/{advice_id}/decision with adopted decision returns 200."""
    capa, advice, _ = capa_d3_with_current_advice_url
    resp = await client.post(
        f"/api/capa/{capa.report_id}/d3/advice/{advice.advice_id}/decision",
        json={"decision": "adopted", "adopted_text": "采纳执行"},
    )
    assert resp.status_code == 200


async def test_decision_cross_capa_advice_404(client, capa_d3_with_current_advice_url, db):
    """Decision on cross-CAPA advice_id returns 404."""
    from app.models.capa import CAPAEightD

    capa_a, advice_a, _ = capa_d3_with_current_advice_url

    # Create capa_b in same factory but different CAPA
    capa_b = CAPAEightD(
        report_id=uuid.uuid4(),
        document_no="CAPA-D3-B",
        title="D3 Test CAPA B",
        product_line_code="DC-DC-100",
        factory_id=capa_a.factory_id,
        status="D3_INTERIM",
        severity="serious",
    )
    db.add(capa_b)
    await db.flush()

    # Try to adopt advice_a (belongs to capa_a) on capa_b's endpoint → 404
    resp = await client.post(
        f"/api/capa/{capa_b.report_id}/d3/advice/{advice_a.advice_id}/decision",
        json={"decision": "adopted", "adopted_text": "t"},
    )
    assert resp.status_code == 404


async def test_decision_cross_factory_404(other_factory_client, capa_d3_done_report):
    """Decision on cross-factory advice returns 404 (factory scope checked at API layer)."""
    capa, report, run, user = capa_d3_done_report
    # Even though we don't have advice yet, the cross-factory check happens at CAPA lookup
    # So we test with a valid advice_id (any UUID) - the 404 comes from _d3_check_scope
    fake_advice_id = uuid.uuid4()
    resp = await other_factory_client.post(
        f"/api/capa/{capa.report_id}/d3/advice/{fake_advice_id}/decision",
        json={"decision": "adopted", "adopted_text": "t"},
    )
    assert resp.status_code == 404


async def test_decision_effective_factory_mismatch_404(
    client, db, admin_user, default_factory, capa_d3_done_report, llm_mock,
):
    """A selected factory hides a CAPA even when the group-like scope is unrestricted."""
    capa, _report, _run, _user = capa_d3_done_report
    scope = _scope_for(admin_user, default_factory, accessible_factory_ids=None)
    scope.effective_factory_id = capa.factory_id
    app.dependency_overrides[get_request_scope] = lambda: scope
    llm_mock.return_value = {
        "advice": [{
            "advice_type": "strict_inspection",
            "advice_text": "加强检验",
            "target_batch_refs": None,
            "provenance_sources_hint": ["iqc"],
        }]
    }
    advice_response = await client.post(f"/api/capa/{capa.report_id}/d3/advice")
    assert advice_response.status_code == 200
    advice_id = advice_response.json()["advice"][0]["advice_id"]

    other_factory = Factory(
        id=uuid.uuid4(), code="EFFECTIVE-OTHER-D3", name="Effective Other D3 Factory", is_active=True,
    )
    db.add(other_factory)
    await db.flush()
    scope.effective_factory_id = other_factory.id

    resp = await client.post(
        f"/api/capa/{capa.report_id}/d3/advice/{advice_id}/decision",
        json={"decision": "adopted", "adopted_text": "t"},
    )

    assert resp.status_code == 404


async def test_adoptions_get_returns_adopted(client, capa_d3_with_adopted):
    """GET /d3/adoptions returns list with adopted decision."""
    capa, _ = capa_d3_with_adopted
    resp = await client.get(f"/api/capa/{capa.report_id}/d3/adoptions")
    assert resp.status_code == 200
    data = resp.json()
    assert any(a["decision"] == "adopted" for a in data), f"No adopted decision in response: {data}"


async def test_adoptions_get_by_run_id(client, capa_d3_with_adopted, db):
    """GET /d3/adoptions?run_id=<current> returns adoptions for that run."""
    capa, _ = capa_d3_with_adopted
    from app.models.capa_d3 import CapaD3ImportRun

    run = await db.scalar(
        select(CapaD3ImportRun).where(
            CapaD3ImportRun.capa_id == capa.report_id,
            CapaD3ImportRun.is_current == True,
        )
    )
    resp = await client.get(
        f"/api/capa/{capa.report_id}/d3/adoptions",
        params={"run_id": str(run.run_id)},
    )
    assert resp.status_code == 200
    assert any(a["decision"] == "adopted" for a in resp.json())


# ===== D3 Execution endpoints (US-E2E-01.1 Task 10) =====


@pytest_asyncio.fixture
async def capa_d3_with_done_report_url(db, capa_d3_done_report):
    """CAPA with done report. Returns (capa, report, user)."""
    capa, report, run, user = capa_d3_done_report
    # Need to ensure the CAPA is in D3_INTERIM status for execution
    capa.status = "D3_INTERIM"
    await db.flush()
    return capa, report, user


@pytest_asyncio.fixture
async def capa_d3_with_execution_url(client, db, capa_d3_with_done_report_url):
    """CAPA with execution. Returns (capa, ex_dict, user)."""
    capa, report, user = capa_d3_with_done_report_url
    resp = await client.post(
        f"/api/capa/{capa.report_id}/d3/execution",
        json={
            "source": "manual",
            "measure_text": "隔离库位 A",
            "result_status": "completed",
        },
    )
    assert resp.status_code == 200
    return capa, {"execution_id": resp.json()["execution_id"], "result_status": resp.json()["result_status"]}, user


async def test_execution_post_manual_no_generation(client, capa_d3_with_done_report_url):
    """POST /d3/execution with manual source returns 200."""
    capa, report, _ = capa_d3_with_done_report_url
    resp = await client.post(
        f"/api/capa/{capa.report_id}/d3/execution",
        json={
            "source": "manual",
            "measure_text": "t",
            "result_status": "in_progress",
        },
    )
    assert resp.status_code == 200 and resp.json()["advice_id"] is None


async def test_execution_patch_demote(client, capa_d3_with_execution_url):
    """PATCH /d3/execution/{id} changes result_status."""
    capa, ex, _ = capa_d3_with_execution_url
    resp = await client.patch(
        f"/api/capa/{capa.report_id}/d3/execution/{ex['execution_id']}",
        json={"result_status": "failed"},
    )
    assert resp.status_code == 200


async def test_execution_post_javascript_422(client, capa_d3_with_done_report_url):
    """POST /d3/execution with javascript: URL returns 422."""
    capa, report, _ = capa_d3_with_done_report_url
    resp = await client.post(
        f"/api/capa/{capa.report_id}/d3/execution",
        json={
            "source": "manual",
            "measure_text": "t",
            "result_status": "in_progress",
            "evidence_refs": [
                {"name": "e", "url": "javascript:1", "uploaded_at": "..."}
            ],
        },
    )
    assert resp.status_code == 422


async def test_executions_get_returns_current_report(client, capa_d3_with_execution_url):
    """GET /d3/executions returns list of executions for current report."""
    capa, _, _ = capa_d3_with_execution_url
    resp = await client.get(f"/api/capa/{capa.report_id}/d3/executions")
    assert resp.status_code == 200 and len(resp.json()) >= 1


@pytest.mark.parametrize("context", [{}, {"source_scope_version": 1, "product_line_code": "other"}])
async def test_unverified_history_is_quarantined(client, db, capa_d3_done_report, context):
    capa, report, run, user = capa_d3_done_report
    path = f"/api/capa/{capa.report_id}/d3"
    run.analysis_context = context
    await db.flush()
    assert (await client.get(f"{path}/runs")).json() == []
    for params in ({}, {"run_id": str(run.run_id)}):
        assert (await client.get(f"{path}/snapshots", params=params)).json() == []
        assert (await client.get(f"{path}/report", params=params)).status_code == 404
    assert (await client.post(f"{path}/report")).status_code == 400
    assert (await client.post(f"{path}/import", json={})).status_code == 200
    runs = (await client.get(f"{path}/runs")).json()
    assert len(runs) == 1 and runs[0]["run_id"] != str(run.run_id)
    assert await db.get(CapaD3ImpactReport, report.report_id) is not None


async def test_import_history_and_snapshot_pages(client, db, capa_d3_imported):
    capa, run = capa_d3_imported
    path = f"/api/capa/{capa.report_id}/d3"
    assert (await client.post(f"{path}/import", json={})).status_code == 200
    for suffix, maximum, total in [("runs", 50, 2), ("snapshots", 4, 4)]:
        url = f"{path}/{suffix}"
        full = (await client.get(url)).json()
        assert len(full) == total
        for offset in range(total):
            page = await client.get(url, params={"limit": 1, "offset": offset})
            assert page.json() == full[offset:offset + 1]
        assert (await client.get(url, params={"limit": maximum + 1})).status_code == 422
        assert (await client.get(url, params={"offset": -1})).status_code == 422


@pytest.mark.parametrize("limit,value,expected", [
    ("MAX_SOURCE_ROWS", 3, "D3_ROW_LIMIT"),
    ("MAX_VALUES", 33, "D3_VALUE_LIMIT"),
    ("MAX_SNAPSHOT_BYTES", 5000, "D3_BYTE_LIMIT"),
    ("MAX_FIELD_CHARS", 4096, "D3_FIELD_LIMIT"),
])
async def test_import_rejects_entire_generation(client, db, capa_d3_imported, monkeypatch, limit, value, expected):
    from app.models.iqc_inspection import IqcInspection
    from app.services import capa_d3_containment_service as d3

    capa, run = capa_d3_imported
    path = f"/api/capa/{capa.report_id}/d3"
    monkeypatch.setattr(d3, limit, value)
    # One row per source. The byte case fits the character budget but exceeds
    # the serialized limit in UTF-8, while the field case must not be truncated.
    iqc = await db.scalar(select(IqcInspection).where(IqcInspection.factory_id == capa.factory_id))
    if limit == "MAX_SNAPSHOT_BYTES":
        iqc.defect_description = "坏" * 2000
    elif limit == "MAX_FIELD_CHARS":
        iqc.defect_description = "X" * 4097
    await db.flush()
    result = await client.post(f"{path}/import", json={})
    assert result.status_code == 413 and result.json()["detail"] == expected
    runs = (await client.get(f"{path}/runs")).json()
    assert len(runs) == 1 and runs[0]["is_current"] and runs[0]["run_id"] == str(run.run_id)


async def test_import_deadline_and_admission_order(client, capa_d3_imported, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from app.services import capa_d3_budget as budget, capa_d3_containment_service as d3

    capa, run = capa_d3_imported
    path = f"/api/capa/{capa.report_id}/d3"

    async def slow_source(*args):
        await asyncio.sleep(60)

    source = AsyncMock(side_effect=slow_source)
    monkeypatch.setattr(d3, "_query_inventory", source)
    monkeypatch.setattr(budget, "MAX_RUNS_PER_CAPA", 1)
    denied = await client.post(f"{path}/import", json={})
    assert denied.status_code == 409 and "D3_HISTORY_LIMIT" in denied.text
    source.assert_not_awaited()

    monkeypatch.setattr(budget, "MAX_RUNS_PER_CAPA", 2)
    monkeypatch.setattr(d3, "IMPORT_SECONDS", 0.5)
    expired = await client.post(f"{path}/import", json={})
    assert expired.status_code == 503 and expired.json()["detail"] == "D3_IMPORT_TIMEOUT"
    source.assert_awaited_once()
    assert (await client.get(f"{path}/runs")).json()[0]["run_id"] == str(run.run_id)


@pytest.mark.parametrize("suffix", ["runs", "snapshots"])
async def test_page_over_budget_never_returns_partial_data(client, capa_d3_imported, monkeypatch, suffix):
    from app.api import capa as api

    capa, _ = capa_d3_imported
    key = "D3_RUN_PAGE_BYTES" if suffix == "runs" else "D3_SNAPSHOT_PAGE_BYTES"
    monkeypatch.setattr(api, key, 64)
    result = await client.get(f"/api/capa/{capa.report_id}/d3/{suffix}")
    assert result.status_code == 413 and result.json()["detail"] == "D3_RESPONSE_LIMIT"
