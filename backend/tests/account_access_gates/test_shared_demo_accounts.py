"""Shared previews must use the login page's existing identities, across modules and retries."""
from pathlib import Path
import runpy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from app.core.security import hash_password
from app.models.role import RoleDefinition
from app.models.user import User

ROOT = Path(__file__).resolve().parents[3]
INITIALIZER = ROOT / "scripts/oracle-preview-initialize.py"
PREVIEW = runpy.run_path(str(INITIALIZER))
ENROLL = runpy.run_path(str(ROOT / "deploy/r6-acceptance/enroll.py"))

# Independent of the definitions under test. A new feature must not add a login.
DEMO = {"viewer": "viewer", "demo-engineer": "field_qe", "demo-manager": "manager"}
PRIVATE_PORTAL = {"engineer": "field_qe", "manager": "manager"}


async def inventory(db):
    await db.flush()
    rows = await db.execute(
        select(User.username, User.user_id, RoleDefinition.role_key)
        .outerjoin(RoleDefinition, User.role_id == RoleDefinition.id)
    )
    return {name: (identity, role) for name, identity, role in rows}


@pytest.mark.requires_db
async def test_shared_preview_reuses_the_same_demo_logins_on_retry(db, admin_user):
    logins = [PREVIEW["PUBLIC_VIEWER"], *PREVIEW["public_demo_accounts"]()]
    assert sorted(item["username"] for item in logins) == sorted(DEMO)
    assert PREVIEW["SHARED_ROLES"] == PRIVATE_PORTAL
    roles = dict((await db.execute(select(RoleDefinition.role_key, RoleDefinition.id))).all())
    sources = {}
    for name, role in {"viewer": "viewer", **PRIVATE_PORTAL}.items():
        user = User(username=name, password_hash=hash_password(uuid4().hex), role_id=roles[role],
                    legacy_role=role, factory_id=admin_user.factory_id, is_active=True)
        db.add(user)
        if name in PRIVATE_PORTAL:
            sources[name] = user
    before = await inventory(db)

    async def prepare():
        return {identity async for identity, _ in PREVIEW["enable_public_demo_users"](
            db, text, hash_password, sources,
        )}

    enabled = await prepare()
    first = await inventory(db)
    assert first.keys() - before.keys() == DEMO.keys() - {'viewer'}
    assert all(first[name] == value for name, value in before.items())
    assert {name: first[name][1] for name in DEMO} == DEMO
    assert enabled == {first[name][0] for name in DEMO if name != "viewer"}
    assert await prepare() == enabled
    assert await inventory(db) == first


@pytest.mark.requires_db
async def test_r6_adds_no_feature_specific_account_and_keeps_report_owner(db, admin_user, monkeypatch):
    monkeypatch.setitem(ENROLL["demo_accounts"].__globals__, "INITIALIZER", str(INITIALIZER))
    assert ENROLL["SHARED_ROLES"] == PRIVATE_PORTAL
    admin_user.username = ENROLL["ADMIN_EMAIL"]
    before = await inventory(db)
    tenant = SimpleNamespace(slug="r6-" + uuid4().hex)
    inputs = {"shared_passwords": {name: uuid4().hex for name in PRIVATE_PORTAL}}
    seed = ENROLL["prepare_fixture"]
    _, report, _, created = await seed(db, tenant, inputs)
    first = await inventory(db)
    expected = DEMO | PRIVATE_PORTAL
    assert created
    assert first.keys() - before.keys() == set(expected)
    assert all(first[name] == value for name, value in before.items())
    assert {name: first[name][1] for name in expected} == expected
    assert report.created_by == first["demo-engineer"][0]
    original = report.report_id, report.created_by
    _, existing, _, created = await seed(db, tenant, inputs)
    assert not created and (existing.report_id, existing.created_by) == original
    assert await inventory(db) == first
