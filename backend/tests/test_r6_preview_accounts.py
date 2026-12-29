"""Exercise the real R6 seed, login projection and read-only receipt actor query."""
from pathlib import Path
import runpy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, text, update
from starlette.requests import Request

from app.api.auth import login
from app.config import settings
from app.models.factory import UserFactory
from app.models.fmea import FMEADocument
from app.models.role import RolePermission, UserProductLine
from app.models.user import User
from app.schemas.auth import LoginRequest
from app.schemas.fmea import GraphDataSchema

ROOT = Path(__file__).resolve().parents[2]
ENROLL = runpy.run_path(str(ROOT / "deploy/r6-acceptance/enroll.py"))
REMOTE = runpy.run_path(str(ROOT / "scripts/oracle-shared-test-remote.py"))


@pytest.mark.requires_db
async def test_demo_login_scope_and_receipt_follow_current_actor_grants(db, admin_user, monkeypatch):
    # Mirror compose.preview.yml without bypassing login checks.
    monkeypatch.setattr(settings, "E2E_MODE", False)
    monkeypatch.setattr(settings, "DEMO_ACCOUNT_MODE", "preview")
    monkeypatch.setitem(ENROLL["demo_accounts"].__globals__, "INITIALIZER", str(ROOT / "scripts/oracle-preview-initialize.py"))
    admin_user.username = ENROLL["ADMIN_EMAIL"]
    await db.flush()
    tenant = SimpleNamespace(slug="r6-" + uuid4().hex)
    inputs = {"shared_passwords": {name: uuid4().hex for name in ENROLL["SHARED_ROLES"]}}
    seed = ENROLL["prepare_fixture"]
    _, report, fmea_id, created = await seed(db, tenant, inputs)
    assert created and report.status == "D4_ROOT_CAUSE" and not report.d4_root_cause
    assert not (await seed(db, tenant, inputs))[-1]
    doc = await db.get(FMEADocument, fmea_id)
    assert (doc.factory_id, doc.product_line_code) == (report.factory_id, report.product_line_code)
    graph = GraphDataSchema.model_validate(doc.graph_data)
    assert graph.wizardScope and graph.wizardScope.wizard_completed
    nodes = {node.id: node for node in graph.nodes}
    mode, = [e.target for e in graph.edges if e.type == "CAUSE_OF" and e.source == report.fmea_node_id]
    assert any(e.type == "HAS_FAILURE_MODE" and e.target == mode
               and nodes[e.source].type == "ProcessStep" for e in graph.edges)
    effects = [nodes[e.target] for e in graph.edges if e.type == "EFFECT_OF" and e.source == mode]
    assert [e.severity for e in effects] == [4, 9]
    assert all(e.severity == max(e.severity_plant, e.severity_customer, e.severity_user) for e in effects)
    assert nodes[report.fmea_node_id].occurrence == 6
    assert [nodes[e.target].detection for e in graph.edges
            if e.type == "DETECTED_BY" and e.source == report.fmea_node_id] == [5]
    pending, = [e.source for e in graph.edges if e.type == "CAUSE_OF" and e.target == mode
                and e.source != report.fmea_node_id]
    assert not any(e.type == "DETECTED_BY" and e.source in (mode, pending) for e in graph.edges)
    assert not await db.scalar(select(User).where(User.username == "r6-staff"))
    assert (await db.get(User, report.created_by)).username == "demo-engineer"

    for name, (role, password) in ENROLL["demo_accounts"]().items():
        request = Request({"type": "http", "headers": [], "client": (str(uuid4()), 0)})
        result = await login(LoginRequest(username=name, password=password), request, db)
        actor = result.user
        if role == "viewer":
            assert actor.permissions["fmea"] == 1
        assert actor.role_key == role and not actor.bypass_row_level_security
        assert actor.factory_scope["default_factory_id"] == str(report.factory_id)
        assert {row["product_line_code"] for row in actor.product_lines} == {
            "DC-DC-100", report.product_line_code,
        }
        assert (actor.permissions["capa"], actor.permissions["agent_task"]) == {
            "field_qe": (3, 2), "manager": (4, 0), "viewer": (1, 0),
        }[role]
    for name in ENROLL["SHARED_ROLES"]:
        private = await db.scalar(select(User).where(User.username == name))
        assert private.factory_id != report.factory_id
        assert not await db.scalar(select(UserFactory).filter_by(user_id=private.user_id, factory_id=report.factory_id))
        assert not await db.scalar(select(UserProductLine).filter_by(
            user_id=private.user_id, product_line_code=report.product_line_code))

    # Run the controller's actual PostgreSQL target CTE, replacing only psql variables.
    cte = REMOTE["R6_CHAT_QUERY"].split("WITH target AS (", 1)[1].split("), approved AS (", 1)[0]
    sql = text(cte.replace(":'report_id'", ":report_id").replace(":'fmea_id'", ":fmea_id"))
    params = {"report_id": report.report_id, "fmea_id": fmea_id}
    engineer = await db.get(User, report.created_by)
    engineer.username = "renamed-demo"
    await db.flush()
    assert (await db.execute(sql, params)).one().actor == engineer.user_id
    for revoke in (
        update(User).filter_by(user_id=engineer.user_id).values(is_active=False),
        delete(UserFactory).filter_by(user_id=engineer.user_id, factory_id=report.factory_id),
        delete(UserProductLine).filter_by(user_id=engineer.user_id, product_line_code=report.product_line_code),
        *(update(RolePermission).filter_by(role_id=engineer.role_id, module=module).values(permission_level=level)
          for module, level in (("agent_task", 1), ("capa", 2), ("fmea", 0))),
    ):
        savepoint = await db.begin_nested()
        await db.execute(revoke)
        assert not (await db.execute(sql, params)).all()
        await savepoint.rollback()
