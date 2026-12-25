"""Approved account and grant behaviors exercised through the real HTTP routes."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, update

from app.core.permissions import Module, PermissionLevel
from app.models.factory import Factory, UserFactory
from app.models.iqc_inspection import IqcInspection
from app.models.role import RoleDefinition, UserProductLine
from app.models.supplier import Supplier
from app.models.user import User

pytestmark = pytest.mark.asyncio

USERS = "/api/auth/users"
ROLES = "/api/admin/roles"
INSPECTIONS = "/api/iqc/inspections"


def line_codes(account):
    return {line["product_line_code"] for line in account["product_lines"]}


async def account_data(case, headers):
    response = await case.api.get("/api/auth/me", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def managed_account(case, user_id):
    response = await case.api.get(USERS, headers=case.admin)
    assert response.status_code == 200, response.text
    return next(account for account in response.json() if account["user_id"] == str(user_id))


async def add_inspection(case, line, factory_id, *, judged=False):
    tag = uuid4().hex[:10]
    supplier = Supplier(
        factory_id=factory_id, supplier_no=f"AU-{tag}", name="门禁用供应商", short_name=f"AU-{tag}",
        status="approved", product_scope=line, created_by=case.engineer_id,
    )
    case.db.add(supplier)
    await case.db.flush()
    inspection = IqcInspection(
        factory_id=factory_id, supplier_id=supplier.supplier_id, inspection_no=f"IQC-AU-{tag}",
        product_line_code=line, part_no="PV42", part_revision="B", lot_no="L1120", lot_qty=500, sample_qty=32,
        status="judged" if judged else "pending", inspection_result="rejected" if judged else "pending",
        defect_qty=3 if judged else 0, inspected_by=case.engineer_id,
        judged_by=case.engineer_id if judged else None, judged_at=datetime.now(UTC) if judged else None,
    )
    case.db.add(inspection)
    await case.db.flush()
    return f"{INSPECTIONS}/{inspection.inspection_id}", str(inspection.inspection_id)


@pytest.mark.parametrize("actor", ["viewer", "engineer", "manager"])
async def test_auth_01_business_accounts_get_own_scope_but_cannot_manage_users(auth_case, actor):
    case = auth_case
    headers = getattr(case, actor)
    own = await account_data(case, headers)
    assert own["user_id"] == str(getattr(case, f"{actor}_id"))
    assert own["role_key"]
    assert str(case.factory_id) in own["factory_scope"]["accessible_factory_ids"]
    assert line_codes(own) == {
        "viewer": {case.other_line_code}, "engineer": {case.line},
        "manager": {case.line, case.other_factory_line},
    }[actor]
    original = await managed_account(case, case.viewer_id)
    response = await case.api.get(USERS, headers=headers)
    assert response.status_code == 403, response.text
    response = await case.api.patch(f"{USERS}/{case.viewer_id}", headers=headers, json={"is_active": False})
    assert response.status_code == 403, response.text
    assert await managed_account(case, case.viewer_id) == original


async def test_auth_02_admin_creates_active_viewer_with_factory_and_line(auth_case):
    case = auth_case
    response = await case.api.post("/api/auth/register", headers=case.admin, json={
        "username": f"au-{uuid4().hex[:10]}", "password": case.password,
        "role_key": "viewer", "is_active": True, "factory_ids": [str(case.factory_id)],
        "product_line_codes": [case.other_line_code],
    })
    assert response.status_code in {200, 201}, response.text
    created = response.json()
    assert created["role_key"] == "viewer"
    assert created["is_active"] is True
    login = await case.api.post("/api/auth/login", json={"username": created["username"], "password": case.password})
    assert login.status_code == 200
    effective = login.json()["user"]
    assert effective["factory_scope"]["accessible_factory_ids"] == [str(case.factory_id)]
    assert line_codes(effective) == {case.other_line_code}


async def test_auth_02_empty_scope_duplicate_and_invalid_role_are_distinct(auth_case):
    case = auth_case
    payload = {"username": f"au-{uuid4().hex[:10]}", "password": case.password, "role_key": "viewer"}
    wrong_role = await case.api.post("/api/auth/register", headers=case.admin, json=payload | {"role_key": "unknown-role"})
    assert wrong_role.status_code in {400, 422}, wrong_role.text
    lookup = select(User).where(User.username == payload["username"])
    assert await case.db.scalar(lookup) is None

    created = await case.api.post("/api/auth/register", headers=case.admin, json=payload)
    assert created.status_code in {200, 201}, created.text
    duplicate = await case.api.post("/api/auth/register", headers=case.admin, json=payload)
    assert duplicate.status_code == 409, duplicate.text
    login = await case.api.post("/api/auth/login", json={"username": payload["username"], "password": case.password})
    assert login.status_code == 200
    effective = login.json()["user"]
    assert effective["user_id"] == created.json()["user_id"]
    assert effective["factory_scope"] == {"accessible_factory_ids": [], "default_factory_id": None}
    assert line_codes(effective) == set()
    assert len((await case.db.scalars(lookup)).all()) == 1


async def test_auth_02_invalid_scope_does_not_lead_to_partial_account_creation(auth_case):
    case = auth_case
    payload = {
        "username": f"au-{uuid4().hex[:10]}", "password": case.password, "role_key": "viewer",
        "is_active": True, "factory_ids": [str(case.factory_id)], "product_line_codes": [case.other_factory_line],
    }
    response = await case.api.post("/api/auth/register", headers=case.admin, json=payload)
    assert response.status_code in {400, 403, 422}, response.text
    assert await case.db.scalar(select(User).where(User.username == payload["username"])) is None


async def test_auth_03_iqc_viewer_can_read_but_cannot_edit(auth_case):
    case = auth_case
    path, _ = await add_inspection(case, case.other_line_code, case.factory_id)
    seen = await case.api.get(path, headers=case.viewer)
    assert seen.status_code == 200, seen.text
    viewer_edit = await case.api.put(path, headers=case.viewer, json={"part_name": "错误的 Viewer 写入"})
    assert viewer_edit.status_code == 403, viewer_edit.text
    unchanged = await case.api.get(path, headers=case.viewer)
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["part_name"] == seen.json()["part_name"]


async def test_auth_03_iqc_engineer_can_save_own_line_draft(auth_case):
    case = auth_case
    path, _ = await add_inspection(case, case.line, case.factory_id)
    response = await case.api.put(path, headers=case.engineer, json={"part_name": "林艳补充零件名称"})
    assert response.status_code == 200, response.text
    assert response.json()["part_name"] == "林艳补充零件名称"
    loaded = await case.api.get(path, headers=case.engineer)
    assert loaded.status_code == 200, loaded.text
    assert loaded.json()["part_name"] == "林艳补充零件名称"


async def test_auth_03_iqc_manager_can_approve_own_line_rejected_inspection(auth_case, iqc_concession_payload):
    case = auth_case
    path, _ = await add_inspection(case, case.line, case.factory_id, judged=True)
    approved = await case.api.post(f"{path}/concession", headers=case.manager, json=iqc_concession_payload)
    assert approved.status_code == 200, approved.text
    assert approved.json()["inspection_result"] == "rejected"
    authorization = approved.json()["concession"]
    assert authorization["approved_by"] == str(case.manager_id)
    loaded = await case.api.get(path, headers=case.manager)
    assert loaded.status_code == 200, loaded.text
    assert loaded.json()["inspection_result"] == "rejected"
    assert loaded.json()["concession"]["authorization_id"] == authorization["authorization_id"]


@pytest.mark.parametrize("actor, judged, statuses", [
    ("engineer", True, {403}),
    ("manager", False, {400, 409, 422}),
], ids=["insufficient_role", "wrong_business_state"])
async def test_auth_03_iqc_concession_requires_correct_role_and_state(auth_case, actor, judged, statuses, iqc_concession_payload):
    case = auth_case
    path, _ = await add_inspection(case, case.line, case.factory_id, judged=judged)
    response = await case.api.post(f"{path}/concession", headers=getattr(case, actor), json=iqc_concession_payload)
    assert response.status_code in statuses, response.text
    loaded = await case.api.get(path, headers=case.manager)
    assert loaded.status_code == 200, loaded.text
    assert loaded.json()["inspection_result"] == ("rejected" if judged else "pending")
    assert loaded.json()["concession"] is None


async def test_auth_03_module_level_change_reaches_all_accounts_on_role(auth_case):
    case = auth_case
    engineer = await account_data(case, case.engineer)
    role_key = engineer["role_key"]
    username = f"au-peer-{uuid4().hex[:8]}"
    created = await case.api.post("/api/auth/register", headers=case.admin, json={
        "username": username, "password": case.password, "role_key": role_key,
    })
    assert created.status_code in {200, 201}, created.text
    login = await case.api.post("/api/auth/login", json={"username": username, "password": case.password})
    assert login.status_code == 200
    peer = {"Authorization": f"Bearer {login.json()['access_token']}"}
    before = engineer["permissions"]
    assert before[Module.IQC] == PermissionLevel.EDIT
    expected = before | {Module.IQC: PermissionLevel.VIEW}
    payload = {"permissions": [{"module": module, "level": level} for module, level in expected.items()]}
    response = await case.api.put(f"{ROLES}/{role_key}/permissions", headers=case.admin, json=payload)
    assert response.status_code == 200, response.text
    for headers in (case.engineer, peer):
        updated = await account_data(case, headers)
        assert updated["role_key"] == role_key
        assert updated["permissions"] == expected
    assert (await account_data(case, case.manager))["permissions"][Module.IQC] == PermissionLevel.APPROVE


async def test_auth_04_management_permissions_are_distinct(auth_case):
    case = auth_case
    account_response = await case.api.patch(f"{USERS}/{case.viewer_id}", headers=case.account_admin, json={
        "display_name": "陈岚（账号管理员维护）",
    })
    assert account_response.status_code == 200, account_response.text
    role_list = await case.api.get(ROLES, headers=case.role_admin)
    assert role_list.status_code == 200, role_list.text
    engineer = await account_data(case, case.engineer)
    path = f"{ROLES}/{engineer['role_key']}/permissions"
    payload = {"permissions": [
        {"module": module, "level": level} for module, level in engineer["permissions"].items()
    ]}
    for headers in (case.account_admin, case.viewer):
        response = await case.api.put(path, headers=headers, json=payload)
        assert response.status_code == 403, response.text
    forbidden = await case.api.patch(f"{USERS}/{case.viewer_id}", headers=case.role_admin, json={"is_active": False})
    assert forbidden.status_code == 403, forbidden.text
    allowed = await case.api.put(path, headers=case.role_admin, json=payload)
    assert allowed.status_code == 200, allowed.text
    viewer = await account_data(case, case.viewer)
    assert viewer["is_active"] is True
    assert viewer["display_name"] == "陈岚（账号管理员维护）"


async def test_auth_04_scoped_role_manager_cannot_change_administrative_permissions(auth_case):
    case = auth_case

    async def save(role, permissions):
        return await case.api.put(
            f"{ROLES}/{role}/permissions",
            headers=case.role_admin,
            json={"permissions": [{"module": module, "level": level} for module, level in permissions.items()]},
        )

    for headers in (case.role_admin, case.account_admin):
        before = await account_data(case, headers)
        denied = await save(before["role_key"], before["permissions"] | {Module.IQC: PermissionLevel.EDIT})
        assert denied.status_code == 403, denied.text
        assert await account_data(case, headers) == before

    engineer = await account_data(case, case.engineer)
    original = engineer["permissions"]
    for module in (Module.GROUP, Module.USER_MGMT, Module.PERMISSION_MGMT):
        denied = await save(engineer["role_key"], original | {module: PermissionLevel.ADMIN})
        assert denied.status_code == 403, denied.text
        assert (await account_data(case, case.engineer))["permissions"] == original

    expected = original | {Module.IQC: PermissionLevel.VIEW}
    allowed = await save(engineer["role_key"], expected)
    assert allowed.is_success, allowed.text
    assert (await account_data(case, case.engineer))["permissions"] == expected


async def test_auth_04_account_admin_can_assign_lines_to_in_scope_account(auth_case):
    case = auth_case
    response = await case.api.post(f"/api/admin/users/{case.viewer_id}/product-lines", headers=case.account_admin, json={
        "product_line_code": case.line,
    })
    assert response.status_code in {200, 201}, response.text
    assert line_codes(await account_data(case, case.viewer)) == {case.other_line_code, case.line}


async def test_auth_04_role_admin_cannot_change_account_line_grants(auth_case):
    case = auth_case
    response = await case.api.post(f"/api/admin/users/{case.viewer_id}/product-lines", headers=case.role_admin, json={
        "product_line_code": case.line,
    })
    assert response.status_code == 403, response.text
    assert line_codes(await account_data(case, case.viewer)) == {case.other_line_code}


@pytest.mark.parametrize("actor", ["viewer", "account_admin"])
async def test_auth_04_non_global_account_cannot_assign_itself_global_admin(auth_case, actor):
    case = auth_case
    headers = getattr(case, actor)
    original = await account_data(case, headers)
    response = await case.api.patch(f"{USERS}/{original['user_id']}", headers=headers, json={"role_key": "admin"})
    assert response.status_code in {400, 403}, response.text
    assert await account_data(case, headers) == original


async def test_auth_04_delegate_cannot_mutate_account_outside_managed_factory(auth_case):
    case = auth_case
    original = await account_data(case, case.other_factory)
    response = await case.api.patch(f"{USERS}/{original['user_id']}", headers=case.account_admin, json={
        "display_name": "非授权管理员修改",
    })
    assert response.status_code in {403, 404}, response.text
    assert await account_data(case, case.other_factory) == original


async def test_auth_04_delegate_can_only_register_list_and_delete_accounts_in_scope(auth_case):
    case = auth_case
    payload = {"username": f"au-{uuid4().hex[:10]}", "password": case.password, "role_key": case.viewer_role_key}
    for rejected in (
        payload | {"role_key": "admin"},
        payload | {"role_key": case.role_admin_role_key},
        payload | {"factory_ids": [str(case.other_factory_id)]},
    ):
        response = await case.api.post("/api/auth/register", headers=case.account_admin, json=rejected)
        assert response.status_code == 403, response.text
        assert await case.db.scalar(select(User).where(User.username == payload["username"])) is None

    created = await case.api.post("/api/auth/register", headers=case.account_admin, json=payload | {
        "factory_ids": [str(case.factory_id)], "product_line_codes": [case.line],
    })
    assert created.is_success, created.text
    account = created.json()
    assert account["factory_scope"]["accessible_factory_ids"] == [str(case.factory_id)]
    assert line_codes(account) == {case.line}

    remote_id = case.users["other_factory"].user_id
    listed = await case.api.get(USERS, headers=case.account_admin)
    assert listed.is_success, listed.text
    ids = {row["user_id"] for row in listed.json()}
    assert {account["user_id"], str(case.viewer_id)} <= ids
    assert not {str(remote_id), str(case.admin_id)} & ids

    denied = await case.api.delete(f"{USERS}/{remote_id}", headers=case.account_admin)
    assert denied.status_code == 403, denied.text
    assert await case.db.get(User, remote_id) is not None
    allowed = await case.api.delete(f"{USERS}/{account['user_id']}", headers=case.account_admin)
    assert allowed.is_success, allowed.text
    assert await case.db.scalar(select(User).where(User.username == payload["username"])) is None


async def test_auth_04_protected_admin_role_permissions_are_unchanged(auth_case):
    case = auth_case
    original = (await account_data(case, case.admin))["permissions"]
    response = await case.api.put(f"{ROLES}/admin/permissions", headers=case.admin, json={"permissions": []})
    assert response.status_code in {400, 403, 409}, response.text
    assert (await account_data(case, case.admin))["permissions"] == original


async def test_auth_05_disabling_revokes_session_but_preserves_historical_signature(auth_case):
    case = auth_case
    path, _ = await add_inspection(case, case.line, case.factory_id, judged=True)
    credentials = {"username": case.engineer_username, "password": case.password}
    login = await case.api.post("/api/auth/login", json=credentials)
    assert login.status_code == 200
    tokens = login.json()
    live = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert (await case.api.get(path, headers=live)).status_code == 200

    route = f"{USERS}/{case.engineer_id}"
    disabled = await case.api.patch(route, headers=case.admin, json={"is_active": False})
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["is_active"] is False
    denied_login = await case.api.post("/api/auth/login", json=credentials)
    assert denied_login.status_code in {401, 403}, denied_login.text
    refresh = await case.api.post("/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert refresh.status_code in {401, 403}, refresh.text
    assert (await case.api.get(path, headers=live)).status_code in {401, 403}

    historical = await case.api.get(path, headers=case.manager)
    assert historical.status_code == 200, historical.text
    assert historical.json()["judged_by"] == str(case.engineer_id)
    assert historical.json()["judged_at"]
    account = await managed_account(case, case.engineer_id)
    assert account["username"] == case.engineer_username
    assert account["is_active"] is False

    reenabled = await case.api.patch(route, headers=case.admin, json={"is_active": True})
    assert reenabled.status_code == 200, reenabled.text
    assert (await case.api.get(path, headers=live)).status_code == 401
    assert (await case.api.post("/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]})).status_code == 401
    restored = await case.api.post("/api/auth/login", json=credentials)
    assert restored.status_code == 200
    effective = restored.json()["user"]
    assert effective["role_key"] == tokens["user"]["role_key"]
    assert effective["factory_scope"] == tokens["user"]["factory_scope"]
    assert line_codes(effective) == {case.line}
    assert (await case.api.get(path, headers={"Authorization": f"Bearer {restored.json()['access_token']}"})).status_code == 200


@pytest.mark.parametrize("change", [{"is_active": False}, {"role_key": "viewer"}], ids=["disable", "demote"])
async def test_auth_05_last_effective_admin_cannot_be_removed(auth_case, change):
    case = auth_case
    admin_roles = select(RoleDefinition.id).where(RoleDefinition.role_key == "admin")
    await case.db.execute(update(User).where(User.role_id.in_(admin_roles), User.user_id != case.admin_id)
                          .values(is_active=False))
    response = await case.api.patch(f"{USERS}/{case.admin_id}", headers=case.account_admin, json=change)
    assert response.status_code in {400, 403, 409}, response.text
    assert (await account_data(case, case.admin))["role_key"] == "admin"
    assert (await case.api.get(USERS, headers=case.admin)).status_code == 200


async def test_auth_06_factory_line_choices_include_only_active_lines_of_selected_factory(auth_case):
    case = auth_case
    path = "/api/product-lines"
    sz = await case.api.get(path, headers=case.admin, params={"factory_id": str(case.factory_id), "is_active": True})
    nb = await case.api.get(path, headers=case.admin, params={"factory_id": str(case.other_factory_id), "is_active": True})
    assert sz.status_code == nb.status_code == 200
    assert {item["code"] for item in sz.json()["items"]} == {case.line, case.other_line_code}
    assert {item["code"] for item in nb.json()["items"]} == {case.other_factory_line}


@pytest.mark.parametrize("line_type", ["inactive_line", "other_line_code", "other_factory_line"])
async def test_auth_06_invalid_line_assignment_preserves_existing_grants(auth_case, line_type):
    case = auth_case
    line = getattr(case, line_type)
    response = await case.api.post(f"/api/admin/users/{case.viewer_id}/product-lines", headers=case.admin, json={
        "product_line_code": line,
    })
    assert response.status_code in {400, 403, 409, 422}, response.text
    assert line_codes(await account_data(case, case.viewer)) == {case.other_line_code}


@pytest.mark.parametrize("kind", ["duplicate", "inactive"])
async def test_auth_06_invalid_factory_assignment_preserves_existing_grants(auth_case, kind):
    case = auth_case
    if kind == "inactive":
        factory = Factory(code=f"AU-{uuid4().hex[:10]}", name="已停用工厂", is_active=False)
        case.db.add(factory)
        await case.db.flush()
        ids = [str(case.factory_id), str(factory.id)]
        choices = await case.api.get("/api/auth/factories", headers=case.admin)
        assert choices.status_code == 200, choices.text
        assert str(factory.id) not in {item["id"] for item in choices.json()}
    else:
        ids = [str(case.factory_id), str(case.factory_id)]
    before = await account_data(case, case.viewer)
    response = await case.api.patch(f"{USERS}/{case.viewer_id}", headers=case.admin, json={"factory_ids": ids})
    assert response.status_code in {400, 403, 409, 422}, response.text
    assert await account_data(case, case.viewer) == before


@pytest.mark.parametrize("mode", ["factory_only", "line_only", "mismatched", "matched"])
async def test_auth_07_business_access_requires_intersection_of_factory_and_line(auth_case, mode):
    case = auth_case
    if mode in {"factory_only", "mismatched", "matched"}:
        case.db.add(UserFactory(user_id=case.no_scope_id, factory_id=case.factory_id))
    if mode in {"line_only", "matched"}:
        case.db.add(UserProductLine(user_id=case.no_scope_id, product_line_code=case.line))
    elif mode == "mismatched":
        case.db.add(UserProductLine(user_id=case.no_scope_id, product_line_code=case.other_factory_line))
    await case.db.flush()
    path, inspection_id = await add_inspection(case, case.line, case.factory_id)
    listed = await case.api.get(INSPECTIONS, headers=case.no_scope, params={"keyword": "L1120"})
    assert listed.status_code == 200, listed.text
    detail = await case.api.get(path, headers=case.no_scope)
    if mode == "matched":
        assert detail.status_code == 200, detail.text
        assert {row["inspection_id"] for row in listed.json()["items"]} >= {inspection_id}
    else:
        assert listed.json()["total"] == 0, listed.text
        assert detail.status_code in {403, 404}, detail.text


async def test_auth_08_revoking_factory_removes_line_and_readding_does_not_restore_it(auth_case):
    case = auth_case
    route = f"{USERS}/{case.viewer_id}"
    allowed = await case.api.patch(route, headers=case.admin, json={
        "factory_ids": [str(case.factory_id), str(case.other_factory_id)],
    })
    assert allowed.status_code == 200, allowed.text
    assigned = await case.api.post(f"/api/admin/users/{case.viewer_id}/product-lines", headers=case.admin, json={
        "product_line_code": case.other_factory_line,
    })
    assert assigned.status_code in {200, 201}, assigned.text
    initial = await account_data(case, case.viewer)
    assert line_codes(initial) == {case.other_line_code, case.other_factory_line}

    removed = await case.api.patch(route, headers=case.admin, json={"factory_ids": [str(case.factory_id)]})
    assert removed.status_code == 200, removed.text
    viewer = await account_data(case, case.viewer)
    assert viewer["factory_scope"]["accessible_factory_ids"] == [str(case.factory_id)]
    grants = await case.api.get(f"/api/admin/users/{case.viewer_id}/product-lines", headers=case.admin)
    assert grants.status_code == 200, grants.text
    assert {item["product_line_code"] for item in grants.json()} == {case.other_line_code}

    readmitted = await case.api.patch(route, headers=case.admin, json={
        "factory_ids": [str(case.factory_id), str(case.other_factory_id)],
    })
    assert readmitted.status_code == 200, readmitted.text
    assert line_codes(await account_data(case, case.viewer)) == {case.other_line_code}


async def test_auth_09_empty_factory_only_single_and_multi_scope_are_distinct(auth_case):
    case = auth_case
    empty = await account_data(case, case.no_scope)
    assert empty["factory_scope"] == {"accessible_factory_ids": [], "default_factory_id": None}
    assert line_codes(empty) == set()
    updated = await case.api.patch(f"{USERS}/{case.no_scope_id}", headers=case.admin, json={
        "factory_ids": [str(case.factory_id)], "default_factory_id": str(case.factory_id),
    })
    assert updated.status_code == 200, updated.text
    factory_only = await account_data(case, case.no_scope)
    assert factory_only["factory_scope"] == {
        "accessible_factory_ids": [str(case.factory_id)], "default_factory_id": str(case.factory_id),
    }
    assert line_codes(factory_only) == set()
    list_response = await case.api.get(INSPECTIONS, headers=case.no_scope)
    assert list_response.status_code == 200, list_response.text
    assert list_response.json()["items"] == [] and list_response.json()["total"] == 0
    one_factory = await account_data(case, case.viewer)
    assert one_factory["factory_scope"]["default_factory_id"] == str(case.factory_id)
    assert line_codes(one_factory) == {case.other_line_code}
    multi = await account_data(case, case.manager)
    assert set(multi["factory_scope"]["accessible_factory_ids"]) == {str(case.factory_id), str(case.other_factory_id)}
    assert line_codes(multi) == {case.line, case.other_factory_line}


async def test_auth_09_default_factory_is_selection_and_does_not_implicitly_grant_access(auth_case):
    case = auth_case
    await case.db.execute(delete(UserFactory).where(UserFactory.user_id == case.viewer_id))
    await case.db.execute(update(User).where(User.user_id == case.viewer_id).values(factory_id=case.factory_id))
    path, _ = await add_inspection(case, case.other_line_code, case.factory_id)
    effective = await account_data(case, case.viewer)
    assert effective["factory_scope"]["accessible_factory_ids"] == []
    assert line_codes(effective) == set()
    detail = await case.api.get(path, headers=case.viewer)
    assert detail.status_code in {403, 404}, detail.text


async def test_auth_09_multi_factory_total_uses_only_granted_lines(auth_case):
    case = auth_case
    sz, sz_id = await add_inspection(case, case.line, case.factory_id)
    nb, nb_id = await add_inspection(case, case.other_factory_line, case.other_factory_id)
    _, other_id = await add_inspection(case, case.other_line_code, case.factory_id)
    response = await case.api.get(INSPECTIONS, headers=case.manager, params={"keyword": "L1120"})
    assert response.status_code == 200, response.text
    ids = {item["inspection_id"] for item in response.json()["items"]}
    assert {sz_id, nb_id} <= ids and other_id not in ids
    for path, factory in ((sz, case.factory_id), (nb, case.other_factory_id)):
        allowed = await case.api.get(path, headers=case.manager, params={"factory_id": str(factory)})
        assert allowed.status_code == 200, allowed.text


async def test_auth_10_add_remove_and_change_default_in_one_save(auth_case):
    case = auth_case
    view_before = await account_data(case, case.viewer)
    response = await case.api.patch(f"{USERS}/{case.viewer_id}", headers=case.admin, json={
        "factory_ids": [str(case.factory_id), str(case.other_factory_id)], "default_factory_id": str(case.other_factory_id),
        "product_line_codes": [case.other_factory_line, case.line],
    })
    assert response.status_code == 200, response.text
    view_after = await account_data(case, case.viewer)
    assert view_after["role_key"] == view_before["role_key"]
    assert view_after["factory_scope"]["default_factory_id"] == str(case.other_factory_id)
    assert set(view_after["factory_scope"]["accessible_factory_ids"]) == {str(case.factory_id), str(case.other_factory_id)}
    assert line_codes(view_after) == {case.other_factory_line, case.line}


async def test_auth_10_role_only_update_preserves_explicit_scope(auth_case):
    case = auth_case
    before = await account_data(case, case.viewer)
    engineer = await account_data(case, case.engineer)
    response = await case.api.patch(f"{USERS}/{case.viewer_id}", headers=case.admin, json={"role_key": engineer["role_key"]})
    assert response.status_code == 200, response.text
    after = await account_data(case, case.viewer)
    assert after["role_key"] == engineer["role_key"]
    assert after["factory_scope"] == before["factory_scope"]
    assert line_codes(after) == line_codes(before)


async def test_auth_10_explicit_empty_line_update_preserves_role_and_factory_only(auth_case):
    case = auth_case
    before = await account_data(case, case.viewer)
    response = await case.api.patch(f"{USERS}/{case.viewer_id}", headers=case.admin, json={"product_line_codes": []})
    assert response.status_code == 200, response.text
    after = await account_data(case, case.viewer)
    assert after["role_key"] == before["role_key"]
    assert after["factory_scope"] == before["factory_scope"]
    assert line_codes(after) == set()


@pytest.mark.parametrize("invalid", ["default_factory", "product_line"])
async def test_auth_10_invalid_update_does_not_partially_change_role_or_factories(auth_case, invalid):
    case = auth_case
    before = await account_data(case, case.viewer)
    engineer = await account_data(case, case.engineer)
    payload = {"role_key": engineer["role_key"], "factory_ids": [str(case.other_factory_id)]}
    if invalid == "default_factory":
        payload["default_factory_id"] = str(case.factory_id)
    else:
        payload["product_line_codes"] = [case.line]
    response = await case.api.patch(f"{USERS}/{case.viewer_id}", headers=case.admin, json=payload)
    assert response.status_code in {400, 403, 409, 422}, response.text
    assert await account_data(case, case.viewer) == before


async def test_auth_06_directory_and_assignment_candidates_have_different_scopes(auth_case):
    case = auth_case
    path = "/api/product-lines"
    candidates = path + "/assignment-candidates"
    params = {"factory_id": str(case.factory_id)}
    directory = await case.api.get(path, headers=case.viewer, params=params)
    assert directory.status_code == 200, directory.text
    assert {line["code"] for line in directory.json()["items"]} == {case.other_line_code}
    assert (await case.api.get(candidates, headers=case.viewer, params=params)).status_code == 403
    assert (await case.api.get(path, headers=case.account_admin, params=params)).json()["items"] == []
    choices = await case.api.get(candidates, headers=case.account_admin, params=params)
    assert {line["code"] for line in choices.json()["items"]} == {case.line, case.other_line_code}
    denied = await case.api.get(candidates, headers=case.account_admin, params={
        "factory_id": str(case.other_factory_id),
    })
    assert denied.status_code == 403
