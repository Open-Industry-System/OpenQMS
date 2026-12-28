"""MSA-15: factory-wide gauges remain bounded by the viewer's factory grants."""
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.permissions import Module, PermissionLevel
from app.core.security import hash_password
from app.database import get_db
from app.main import app
from app.models.factory import Factory, UserFactory
from app.models.gauge import Gauge
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.services.gauge_service import list_gauges
from tests.session_tokens import employee_token, seed_employee_session

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]


@pytest.fixture
async def inventory(db, viewer_user):
    a, b, c = [Factory(code=uuid4().hex[:12], name=name) for name in ("A", "B", "C")]
    db.add_all([a, b, c])
    await db.flush()
    line, hidden = [ProductLine(code=uuid4().hex[:12], factory_id=a.id, name=name)
                    for name in ("Pump", "Valve")]
    db.add_all([line, hidden])
    await db.flush()
    created = datetime.now(UTC)
    for index, (factory, code, name) in enumerate([
        (a, None, "A"), (b, None, "B"), (a, line.code, "Pump"),
        (a, hidden.code, "Valve"), (c, None, "Outside"),
    ]):
        db.add(Gauge(
            gauge_no=uuid4().hex, name=name, factory_id=factory.id, product_line_code=code,
            created_by=viewer_user.user_id, next_calibration_date=date.today() + timedelta(days=5),
            created_at=created + timedelta(seconds=index),
        ))
    await db.flush()
    return a, b, c, line


@pytest.mark.parametrize("all_lines", [False, True])
@pytest.mark.parametrize("path", ["/api/gauges", "/api/gauges/expiring"])
async def test_multi_factory_gauge_lists(db, viewer_user, monkeypatch, inventory, path, all_lines):
    a, b, c, line = inventory
    role = RoleDefinition(role_key=uuid4().hex[:14], name_zh="只读", name_en="Viewer",
                          bypass_row_level_security=all_lines)
    viewer_user.role_definition = role
    viewer_user.factory_id = a.id
    if all_lines:
        viewer_user.password_hash = hash_password(uuid4().hex)
    await db.flush()
    db.add(RolePermission(role_id=role.id, module=Module.MSA, permission_level=PermissionLevel.VIEW))
    db.add_all(UserFactory(user_id=viewer_user.user_id, factory_id=f.id) for f in (a, b))
    db.add(UserProductLine(user_id=viewer_user.user_id, product_line_code=line.code))
    await seed_employee_session(db, viewer_user)
    await db.flush()

    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    headers = {"Authorization": "Bearer " + employee_token({"sub": str(viewer_user.user_id)})}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers) as client:
        async def check(expected, total=None, **params):
            response = await client.get(path, params=params)
            assert response.status_code == 200, response.text
            body = response.json()
            assert [item["name"] for item in body["items"]] == expected
            assert body["total"] == (len(expected) if total is None else total)

        visible = (["Valve"] if all_lines else []) + ["Pump", "B", "A"]
        await check(visible)
        await check(["B"], factory_id=str(b.id))
        assert (await client.get(path, params={"factory_id": str(c.id)})).status_code == 403
        if path == "/api/gauges":
            await check([], search="Outside")
            await check(visible[:1], len(visible), page=1, page_size=1)
            await check(visible[-1:], len(visible), page=len(visible), page_size=1)
        else:
            await check([], days=1)


async def test_gauge_factory_set_distinguishes_unrestricted_and_empty(db, inventory):
    a, b, c, _ = inventory
    assert await list_gauges(db, allowed_factory_ids=[]) == ([], 0)
    assert await list_gauges(db, factory_id=c.id, allowed_factory_ids=[a.id, b.id]) == ([], 0)
    items, total = await list_gauges(db, factory_id=c.id, allowed_factory_ids=None)
    assert total == 1 and items[0].name == "Outside"
