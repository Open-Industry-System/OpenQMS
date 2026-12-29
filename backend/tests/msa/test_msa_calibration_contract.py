"""MSA-01–03 and MSA-15: calibration history, formal use, and access boundaries."""

from datetime import date, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import settings
from app.core.permissions import PermissionLevel
from app.core.tenant_context import TenantContextMiddleware
from app.database import get_db
from app.main import app
from app.models.attribute import AttributeStudy
from app.models.audit import AuditLog
from app.models.factory import Factory
from app.models.gauge import Gauge, GaugeCalibration
from app.models.grr import GrrMeasurement, GrrResult, GrrStudy
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.user import User
from tests.session_tokens import employee_token, seed_employee_session

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

BLOCKED = {400, 409, 422}
FORBIDDEN = {403, 404}


@pytest.fixture
async def lines(db, default_factory):
    distant = Factory(code=f"MSAF-{uuid4().hex[:8]}", name="其他工厂")
    db.add(distant)
    await db.flush()
    result = {
        key: ProductLine(code=f"MSA-{uuid4().hex[:8]}", name=key, factory_id=factory.id)
        for key, factory in [("pump", default_factory), ("other_line", default_factory), ("other_plant", distant)]
    }
    db.add_all(result.values())
    await db.flush()
    return result


@pytest.fixture
async def actors(db, lines):
    result = {}
    for key, level in [
        ("viewer", PermissionLevel.VIEW),
        ("engineer", PermissionLevel.EDIT),
        ("manager", PermissionLevel.APPROVE),
    ]:
        role = RoleDefinition(role_key=f"msa-{key}-{uuid4().hex[:6]}", name_zh=key, name_en=key)
        db.add(role)
        await db.flush()
        db.add(RolePermission(role_id=role.id, module="msa", permission_level=level))
        person = User(
            username=role.role_key,
            role_id=role.id,
            legacy_role="viewer",
            password_hash="unused",
            factory_id=lines["pump"].factory_id,
        )
        db.add(person)
        await db.flush()
        await seed_employee_session(db, person)
        db.add(UserProductLine(user_id=person.user_id, product_line_code=lines["pump"].code))
        result[key] = person
    await db.flush()
    return result


@pytest.fixture
async def request_as(db, actors, monkeypatch):
    # Use production authentication, scope resolution, and routes against a
    # database transaction which is rolled back after each test.
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:

        async def send(actor, method, path, *, claims=None, headers=None, **kwargs):
            token = employee_token({"sub": str(actors[actor].user_id), **(claims or {})})
            return await client.request(
                method, f"/api{path}", headers={"Authorization": f"Bearer {token}", **(headers or {})}, **kwargs
            )

        yield send


@pytest.fixture
async def make_gauge(db, lines, actors):
    async def create(scope="pump", state="valid"):
        line = lines[scope]
        due = date.today() + timedelta(days=-1 if state == "expired" else 90)
        gauge = Gauge(
            gauge_no=f"PV42-{uuid4().hex[:9]}",
            name="OP20 位移量仪",
            model="PV-20",
            resolution=0.001,
            measuring_range="0–1 mm",
            department="工艺质量",
            location="OP20",
            calibration_cycle_days=90,
            factory_id=line.factory_id,
            product_line_code=line.code,
            created_by=actors["engineer"].user_id,
            status="inactive" if state == "inactive" else "active",
            next_calibration_date=due,
        )
        db.add(gauge)
        await db.flush()
        return gauge

    return create


def gauge_path(gauge):
    return f"/gauges/{gauge.gauge_id}"


def study_path(study):
    return f"/msa/grr/{study.study_id}"


def result_body(response, expected=200):
    assert response.status_code == expected, response.text
    return response.json()


def calibration_data(result="pass", *, certificate="PV-CAL-020", days_ago=0, next_due_days=90):
    return {
        "calibration_date": (date.today() - timedelta(days=days_ago)).isoformat(),
        "result": result,
        "certificate_no": certificate,
        "calibrated_by": "计量实验室",
        "notes": "OP20 位移量仪校准记录",
        "next_calibration_date": (date.today() + timedelta(days=next_due_days)).isoformat(),
    }


async def seed_calibration(db, gauge, result="pass", *, certificate="PV-CAL-020", days_ago=1):
    payload = calibration_data(result, certificate=certificate, days_ago=days_ago)
    payload["calibration_date"] = date.fromisoformat(payload["calibration_date"])
    payload["next_calibration_date"] = date.fromisoformat(payload["next_calibration_date"])
    record = GaugeCalibration(gauge_id=gauge.gauge_id, factory_id=gauge.factory_id, **payload)
    db.add(record)
    await db.flush()
    return record


async def seed_study(db, gauge, engineer, *, completed_by=None, with_result=True, days_ago=1):
    study = GrrStudy(
        study_no=f"GRR-PV42-{uuid4().hex[:8]}",
        characteristic_name="PC-20 导向套定位间隙",
        title="OP20 位移量仪过程监控研究",
        gauge_id=gauge.gauge_id,
        unit="mm",
        tolerance_upper=0.10,
        factory_id=gauge.factory_id,
        product_line_code=gauge.product_line_code,
        status="completed" if completed_by else "ongoing",
        accepted_by=completed_by,
        created_by=engineer,
        study_date=date.today() - timedelta(days=days_ago),
    )
    db.add(study)
    await db.flush()
    if with_result:
        db.add(
            GrrResult(
                study_id=study.study_id,
                factory_id=gauge.factory_id,
                ev=0.001,
                av=0.0,
                grr=0.001,
                pv=0.014,
                tv=0.01404,
                ndc=19,
                grr_percent_tol=0.0,
                grr_percent_tv=7.12,
                ev_percent=7.12,
                av_percent=0.0,
                pv_percent=99.75,
                conclusion="acceptable",
            )
        )
    await db.flush()
    return study


async def test_msa01_registers_traceable_gauge(db, request_as, lines):
    code = f"PV42-{uuid4().hex[:9]}"
    registration = {
        "gauge_no": code,
        "name": "OP20 位移量仪",
        "model": "PV-20",
        "resolution": 0.001,
        "measuring_range": "0–1 mm",
        "department": "工艺质量",
        "location": "OP20",
        "calibration_cycle_days": 90,
    }
    created = result_body(await request_as("engineer", "POST", "/gauges", json=registration))
    reopened = result_body(await request_as("viewer", "GET", f"/gauges/{created['gauge_id']}"))
    assert all(reopened[field] == value for field, value in registration.items())
    persisted = await db.scalar(select(Gauge).where(Gauge.gauge_no == code))
    assert persisted.factory_id == lines["pump"].factory_id


async def test_msa01_adding_calibration_preserves_previous_certificate_and_current_due_date(db, request_as, make_gauge):
    gauge = await make_gauge()
    old = await seed_calibration(db, gauge, certificate="PV-CAL-019", days_ago=90)
    path = gauge_path(gauge)
    previous_id = str(old.calibration_id)
    payload = calibration_data(next_due_days=120)
    response = await request_as("engineer", "POST", path + "/calibrations", json=payload)
    created = result_body(response)
    history = result_body(await request_as("viewer", "GET", path + "/calibrations"))["items"]
    assert [entry["calibration_id"] for entry in history] == [created["calibration_id"], previous_id]
    assert [entry["certificate_no"] for entry in history] == ["PV-CAL-020", "PV-CAL-019"]
    assert all(history[0][field] == value for field, value in payload.items())
    assert (
        result_body(await request_as("viewer", "GET", path))["next_calibration_date"]
        == payload["next_calibration_date"]
    )


async def test_msa01_history_keeps_both_calibration_records(db, request_as, make_gauge):
    # Seed persisted records to isolate history retrieval from the write contract.
    gauge = await make_gauge()
    former = await seed_calibration(db, gauge, certificate="PV-CAL-019", days_ago=90)
    current = await seed_calibration(db, gauge, certificate="PV-CAL-020")
    history = result_body(await request_as("viewer", "GET", gauge_path(gauge) + "/calibrations"))["items"]
    assert [entry["calibration_id"] for entry in history] == [str(current.calibration_id), str(former.calibration_id)]
    assert [entry["certificate_no"] for entry in history] == ["PV-CAL-020", "PV-CAL-019"]


@pytest.mark.parametrize("state", ["valid", "expired", "inactive", "failed", "no-evidence"])
async def test_msa02_formalization_rechecks_gauge_at_time_of_use(db, request_as, make_gauge, actors, state):
    gauge = await make_gauge(state=state)
    if state != "no-evidence":
        await seed_calibration(db, gauge, "fail" if state == "failed" else "pass")
    study = await seed_study(db, gauge, actors["engineer"].user_id)
    path = study_path(study)
    response = await request_as("manager", "POST", path + "/complete")
    current = result_body(await request_as("viewer", "GET", path))
    if state == "valid":
        assert response.status_code == 200, response.text
        assert current["status"] == "completed"
        assert current["accepted_by"] == str(actors["manager"].user_id)
    else:
        assert response.status_code in BLOCKED and current["status"] == "ongoing" and current["accepted_by"] is None, (
            f"{state}: HTTP {response.status_code}, study={current['status']}, accepted_by={current['accepted_by']}"
        )


@pytest.mark.parametrize("state", ["expired", "inactive"])
async def test_msa02_public_creation_rejects_expired_or_disabled_gauges(db, request_as, make_gauge, state):
    gauge = await make_gauge(state=state)
    await seed_calibration(db, gauge)
    response = await request_as(
        "engineer",
        "POST",
        "/msa/grr",
        json={
            "title": "OP20 新研究",
            "method": "average_range",
            "gauge_id": str(gauge.gauge_id),
            "characteristic_name": "PC-20 导向套定位间隙",
            "unit": "mm",
        },
    )
    assert response.status_code in BLOCKED, response.text
    assert await db.scalar(select(GrrStudy).where(GrrStudy.gauge_id == gauge.gauge_id)) is None


async def test_msa03_recalibration_keeps_history_but_does_not_clear_pre_failure_study_for_use(
    db, request_as, make_gauge, actors
):
    gauge = await make_gauge()
    manager_id = actors["manager"].user_id
    engineer_id = actors["engineer"].user_id
    await seed_calibration(db, gauge, certificate="PV-CAL-018", days_ago=60)
    historic = await seed_study(db, gauge, engineer_id, completed_by=manager_id, days_ago=40)
    existing = await seed_study(db, gauge, engineer_id, days_ago=30)
    await seed_calibration(db, gauge, "fail", certificate="PV-CAL-019", days_ago=10)
    await seed_calibration(db, gauge, certificate="PV-CAL-020", days_ago=1)

    previous_result = result_body(await request_as("viewer", "GET", study_path(historic) + "/result"))
    attempted = await request_as("manager", "POST", study_path(existing) + "/complete")
    study = result_body(await request_as("viewer", "GET", study_path(existing)))
    history = result_body(await request_as("viewer", "GET", gauge_path(gauge) + "/calibrations"))["items"]
    assert [entry["certificate_no"] for entry in history] == ["PV-CAL-020", "PV-CAL-019", "PV-CAL-018"]
    assert [entry["result"] for entry in history] == ["pass", "fail", "pass"]
    assert result_body(await request_as("viewer", "GET", study_path(historic) + "/result")) == previous_result
    assert attempted.status_code in BLOCKED and study["accepted_by"] is None, (
        f"Pending impact and applicability review: HTTP {attempted.status_code}, study={study['status']}"
    )


@pytest.mark.parametrize(
    "route,id_field",
    [("/gauges", "gauge_id"), ("/msa/grr", "study_id"), ("/msa/studies", "study_id")],
    ids=["gauge-list", "study-list", "study-overview"],
)
async def test_msa15_viewer_sees_only_authorized_records(db, request_as, make_gauge, actors, route, id_field):
    scopes = ("pump", "other_line", "other_plant")
    scoped_gauges = [await make_gauge(scope) for scope in scopes]
    scoped_records = scoped_gauges
    if id_field == "study_id":
        scoped_records = [await seed_study(db, gauge, actors["engineer"].user_id) for gauge in scoped_gauges]
    expected, *unauthorized = [str(getattr(record, id_field)) for record in scoped_records]

    records = result_body(await request_as("viewer", "GET", route, params={"page_size": 100}))["items"]
    visible = {row[id_field] for row in records}
    assert expected in visible
    assert visible.isdisjoint(unauthorized), f"{route} included unauthorized records"


@pytest.mark.parametrize("scope", ["other_line", "other_plant"])
@pytest.mark.parametrize(
    "method,resource,suffix,payload",
    [
        ("GET", "gauge", "", None),
        ("GET", "gauge", "/calibrations", None),
        ("PUT", "gauge", "", {"status": "inactive"}),
        ("GET", "study", "", None),
        ("GET", "study", "/measurements", None),
        ("GET", "study", "/result", None),
        ("POST", "study", "/complete", None),
    ],
    ids=["gauge", "certificates", "gauge-update", "study", "raw-measurements", "result", "formal-confirmation"],
)
async def test_msa15_direct_requests_enforce_line_and_factory_scope(
    db, request_as, make_gauge, actors, scope, method, resource, suffix, payload
):
    gauge = await make_gauge(scope)
    await seed_calibration(db, gauge)
    study = await seed_study(db, gauge, actors["engineer"].user_id)
    db.add(
        GrrMeasurement(
            study_id=study.study_id,
            factory_id=gauge.factory_id,
            appraiser_name="评价人 A",
            part_no="PV-42-001",
            trial_no=1,
            value=0.050,
        )
    )
    await db.flush()
    path = gauge_path(gauge) if resource == "gauge" else study_path(study)
    response = await request_as(
        "viewer" if method == "GET" else "manager",
        method,
        path + suffix,
        **({"json": payload} if payload else {}),
    )
    await db.refresh(gauge)
    await db.refresh(study)
    unchanged = gauge.status == "active" and study.status == "ongoing" and study.accepted_by is None
    assert response.status_code in FORBIDDEN and unchanged, (
        f"{scope}: HTTP {response.status_code}, gauge={gauge.status}, study={study.status}"
    )
    audit_ids = await db.scalars(
        select(AuditLog.log_id).where(AuditLog.record_id.in_([gauge.gauge_id, study.study_id]))
    )
    assert list(audit_ids) == []


async def test_msa15_viewer_can_read_but_not_change_a_gauge_or_confirm_study(db, request_as, make_gauge, actors):
    gauge = await make_gauge()
    await seed_calibration(db, gauge)
    study = await seed_study(db, gauge, actors["engineer"].user_id)
    g_path = gauge_path(gauge)
    s_path = study_path(study)
    assert result_body(await request_as("viewer", "GET", g_path))["gauge_id"] == str(gauge.gauge_id)
    assert len(result_body(await request_as("viewer", "GET", g_path + "/calibrations"))["items"]) == 1
    assert result_body(await request_as("viewer", "GET", s_path + "/result"))["study_id"] == str(study.study_id)
    for method, path, payload in [
        ("PUT", g_path, {"status": "inactive"}),
        ("POST", g_path + "/calibrations", calibration_data()),
        ("POST", s_path + "/complete", None),
    ]:
        response = await request_as("viewer", method, path, **({"json": payload} if payload else {}))
        assert response.status_code == 403, response.text
    await db.refresh(gauge)
    await db.refresh(study)
    assert gauge.status == "active" and study.accepted_by is None


async def test_msa15_tenant_mismatch_denies_direct_calibration_history_access(db, request_as, make_gauge, monkeypatch):
    gauge = await make_gauge()
    await seed_calibration(db, gauge)
    tenant = SimpleNamespace(id=uuid4(), slug="plant-b", status="active", schema_name="tenant_plant_b", generation=1)

    async def resolve_slug(_middleware, slug):
        assert slug == tenant.slug
        return tenant

    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(TenantContextMiddleware, "_resolve_by_slug", resolve_slug)
    response = await request_as(
        "viewer",
        "GET",
        gauge_path(gauge) + "/calibrations",
        claims={"tenant_id": str(uuid4())},
        headers={"X-Tenant-ID": tenant.slug},
    )
    assert response.status_code == 403, response.text
    assert "tenant mismatch" in response.text.lower()


async def test_msa15_overview_search_filters_authorized_results_before_paging(db, request_as, make_gauge, actors):
    engineer = actors["engineer"].user_id
    gauge = await make_gauge("pump")
    gauge.name = "PV42 独立量仪"
    target = await seed_study(db, gauge, engineer)
    target.title = "OP42 局部测量"
    await seed_study(db, await make_gauge("pump"), engineer)
    hidden = await seed_study(db, await make_gauge("other_line"), engineer)
    hidden.title = target.title
    await db.flush()

    for keyword in [target.study_no.lower(), " op42 ", gauge.name]:
        result = result_body(await request_as("viewer", "GET", "/msa/studies", params={
            "search": keyword, "page_size": 1, "type": "grr",
        }))
        assert result["total"] == 1
        assert [row["study_id"] for row in result["items"]] == [str(target.study_id)]

    denied = result_body(await request_as("viewer", "GET", "/msa/studies", params={"search": hidden.study_no}))
    assert denied["total"] == 0 and denied["items"] == []


@pytest.mark.parametrize("reference", ["calibration", "attribute"])
async def test_msa01_deletion_cannot_remove_gauge_evidence(db, request_as, make_gauge, actors, reference):
    gauge = await make_gauge()
    path = gauge_path(gauge)
    if reference == "calibration":
        linked = await seed_calibration(db, gauge)
    else:
        linked = AttributeStudy(
            study_no=f"ATT-{uuid4().hex[:8]}", title="外观检具", characteristic_name="SC-20",
            gauge_id=gauge.gauge_id, factory_id=gauge.factory_id, product_line_code=gauge.product_line_code,
            created_by=actors["engineer"].user_id,
        )
        db.add(linked)
        await db.flush()
    expected_id = gauge.gauge_id
    link_id = linked.calibration_id if reference == "calibration" else linked.study_id
    denied = await request_as("engineer", "DELETE", path)
    persisted = await db.get(type(linked), link_id, populate_existing=True)
    assert denied.status_code in BLOCKED, (denied.status_code, "deleted" if persisted is None else persisted.gauge_id)
    assert persisted is not None and persisted.gauge_id == expected_id
    assert result_body(await request_as("viewer", "GET", path))["gauge_id"] == str(expected_id)
    assert not await db.scalar(select(AuditLog).where(AuditLog.record_id == expected_id, AuditLog.action == "DELETE"))
