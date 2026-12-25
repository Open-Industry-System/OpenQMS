"""AUTH-17–20 tenant boundaries, audit evidence and grant reconciliation."""

import asyncio
from datetime import datetime
from io import BytesIO
from uuid import uuid4

import pytest
from openpyxl import load_workbook
from sqlalchemy import select, text

from app.models.capa import CAPAEightD
from app.models.iqc_inspection import IqcInspection
from app.models.role import RoleDefinition
from app.models.supplier import Supplier
from app.models.user import User

pytestmark = pytest.mark.requires_db

USERS = "/api/auth/users"
ME = "/api/auth/me"
ROLES = "/api/admin/roles"
AUDIT = "/api/admin/logs/audit"
IQC = "/api/iqc/inspections"


def data(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def line_codes(user):
    return {line["product_line_code"] for line in user["product_lines"]}


async def account(case, headers=None):
    users = data(await case.api.get(USERS, headers=headers or case.admin))
    return next(user for user in users if user["user_id"] == str(case.viewer_id))


async def account_audit(case, headers=None):
    log = data(await case.api.get(AUDIT, headers=headers or case.admin, params={"page_size": 200}))
    return [event for event in log["items"] if event["record_id"] == str(case.viewer_id)]


async def inspection(case, factory_id, line, lot):
    suffix = uuid4().hex[:10]
    supplier = Supplier(
        factory_id=factory_id, supplier_no=f"AUTH-{suffix}", name="验收供应商",
        short_name=f"AUTH-{suffix}", status="approved", created_by=case.manager_id,
    )
    case.db.add(supplier)
    await case.db.flush()
    record = IqcInspection(
        supplier_id=supplier.supplier_id, factory_id=factory_id,
        product_line_code=line, inspection_no=f"IQC-AUTH-{suffix}", lot_no=lot,
        status="pending", inspection_result="pending",
    )
    case.db.add(record)
    await case.db.flush()
    return str(record.inspection_id)


async def test_auth_17_same_username_lists_only_local_account_and_rejects_foreign_update(auth_tenants):
    first, second = auth_tenants
    assert first.viewer_username == second.viewer_username
    for local, remote in ((first, second), (second, first)):
        listed = data(await local.api.get(USERS, headers=local.admin))
        ids = {user["user_id"] for user in listed}
        assert str(local.viewer_id) in ids
        assert str(remote.viewer_id) not in ids
        denied = await local.api.patch(
            f"{USERS}/{remote.viewer_id}", headers=local.admin, json={"display_name": "其他租户账号"},
        )
        assert denied.status_code in {403, 404}, denied.text


async def test_auth_17_allowed_tenant_account_save_returns_current_local_account(auth_tenants):
    local, remote = auth_tenants
    other_before = await account(remote)
    result = await local.api.patch(
        f"{USERS}/{local.viewer_id}", headers=local.admin, json={"display_name": "本租户审核样本"},
    )
    latest = await account(local)
    assert await account(remote) == other_before
    assert data(result)["display_name"] == latest["display_name"] == "本租户审核样本"


@pytest.mark.parametrize("operation", ["role", "factory", "line"])
async def test_auth_17_foreign_grants_rejected_without_local_change(auth_tenants, operation):
    local, remote = auth_tenants
    before = await account(local)
    assert local.factory_id != remote.factory_id
    if operation == "role":
        remote_roles = data(await remote.api.get(ROLES, headers=remote.admin))
        assert remote.engineer_role_key in {role["role_key"] for role in remote_roles}
        response = await local.api.patch(
            f"{USERS}/{local.viewer_id}", headers=local.admin, json={"role_key": remote.engineer_role_key},
        )
    elif operation == "factory":
        listed = data(await remote.api.get("/api/auth/factories", headers=remote.admin))
        assert str(remote.factory_id) in {factory["id"] for factory in listed}
        response = await local.api.patch(
            f"{USERS}/{local.viewer_id}", headers=local.admin, json={"factory_ids": [str(remote.factory_id)]},
        )
    else:
        remote_me = data(await remote.api.get(ME, headers=remote.viewer))
        assert remote.other_line_code in line_codes(remote_me)
        response = await local.api.post(
            f"/api/admin/users/{local.viewer_id}/product-lines", headers=local.admin,
            json={"product_line_code": remote.other_line_code},
        )
    assert response.status_code in {400, 403, 404, 422}, response.text
    assert await account(local) == before


async def test_auth_17_cross_tenant_iqc_detail_and_list(auth_tenants):
    first, second = auth_tenants
    by_tenant = []
    for local in (first, second):
        by_tenant.append(await inspection(local, local.factory_id, local.other_line_code, "C1125"))
        await local.db.commit()
    for local, own_id, remote_id in ((first, *by_tenant), (second, *reversed(by_tenant))):
        own = data(await local.api.get(f"{IQC}/{own_id}", headers=local.viewer))
        assert own["lot_no"] == "C1125"
        denied = await local.api.get(f"{IQC}/{remote_id}", headers=local.viewer)
        assert denied.status_code in {403, 404}, denied.text
        page = data(await local.api.get(IQC, headers=local.viewer))
        assert {item["inspection_id"] for item in page["items"]} == {own_id}
        assert page["total"] == 1


async def test_auth_17_tenant_admin_supplier_export_contains_only_local_rows(auth_tenants):
    first, second = auth_tenants
    supplier_numbers = []
    for local in (first, second):
        await inspection(local, local.factory_id, local.other_line_code, "C1125")
        await local.db.commit()
        number = await local.db.scalar(text("SELECT supplier_no FROM suppliers"))
        supplier_numbers.append(number)
    for local, own_number, remote_number in ((first, *supplier_numbers), (second, *reversed(supplier_numbers))):
        response = await local.api.get(
            "/api/suppliers/export", headers=local.admin, params={"factory_id": str(local.factory_id)},
        )
        assert response.is_success, response.text
        with BytesIO(response.content) as stream:
            workbook = load_workbook(stream, read_only=True)
            try:
                cells = {value for row in workbook.active.values for value in row}
            finally:
                workbook.close()
        assert own_number in cells
        assert remote_number not in cells


async def test_auth_18_account_state_audit_identifies_actor_target_time(auth_case):
    before = await account(auth_case)
    result = await auth_case.api.patch(
        f"{USERS}/{auth_case.viewer_id}", headers=auth_case.admin, json={"is_active": False},
    )
    assert before["is_active"] is True and data(result)["is_active"] is False
    entries = await account_audit(auth_case)
    assert len(entries) == 1
    assert entries[0]["operated_by"] == auth_case.admin_username
    assert datetime.fromisoformat(entries[0]["operated_at"]).utcoffset() is not None
    denied = await auth_case.api.get(AUDIT, headers=auth_case.engineer)
    assert denied.status_code in {401, 403}


@pytest.mark.parametrize("field", ["role_key", "factory_ids", "product_line_codes", "is_active"])
async def test_auth_18_each_change_has_old_new_and_reason(auth_case, field):
    auth = auth_case
    reason = "换线后重新安排来料检验职责"
    path = f"{USERS}/{auth.viewer_id}"
    if field == "product_line_codes":
        path = f"/api/admin/users/{auth.viewer_id}/product-lines"
        result = await auth.api.post(
            path, headers=auth.admin, json={"product_line_code": auth.line, "reason": reason},
        )
        before, after = [auth.other_line_code], [auth.other_line_code, auth.line]
        data(result)
        latest = await account(auth)
        assert line_codes(latest) == set(after)
    else:
        before, after = {
            "role_key": (auth.viewer_role_key, auth.engineer_role_key),
            "factory_ids": ([str(auth.factory_id)], [str(auth.factory_id), str(auth.other_factory_id)]),
            "is_active": (True, False),
        }[field]
        result = data(await auth.api.patch(path, headers=auth.admin, json={field: after, "reason": reason}))
        if field == "factory_ids":
            assert set(result["factory_scope"]["accessible_factory_ids"]) == set(after)
        else:
            assert result[field] == after
    entries = await account_audit(auth)
    assert len(entries) == 1, f"{field} 变更应产生一条可检索的审计记录"
    entry = entries[0]
    assert entry["operated_by"] == auth.admin_username
    for key, expected in (("old_values", before), ("new_values", after)):
        snapshot = entry[key] or {}
        value = snapshot.get(field)
        if isinstance(expected, list):
            assert set(value or []) == set(expected), f"{key} 缺少 {field} 完整值"
        else:
            assert value == expected, f"{key} 缺少 {field} 值"
    assert entry.get("reason") == reason or (entry.get("changed_fields") or {}).get("reason") == reason


async def test_auth_18_rejected_update_leaves_grants_intact_and_a_security_event(auth_case):
    auth = auth_case
    before = await account(auth)
    denied = await auth.api.patch(
        f"{USERS}/{auth.viewer_id}", headers=auth.admin,
        json={"factory_ids": [str(uuid4())], "reason": "厂线授权变更"},
    )
    assert denied.status_code in {400, 422}, denied.text
    assert await account(auth) == before
    events = await account_audit(auth)
    assert any(
        entry["operated_by"] == auth.admin_username
        and entry["action"] in {"DENIED", "REJECTED", "UPDATE_REJECTED"}
        for entry in events
    ), "被拒绝的账号授权应保留带操作者和目标账号的安全记录"


async def test_auth_18_line_removal_has_its_own_audit_event(auth_case):
    auth = auth_case
    path = f"/api/admin/users/{auth.viewer_id}/product-lines"
    data(await auth.api.delete(f"{path}/{auth.other_line_code}", headers=auth.admin))
    assert line_codes(await account(auth)) == set()
    entries = await account_audit(auth)
    assert len(entries) == 1, "撤销产线应产生一条可检索的审计记录"
    assert entries[0]["operated_by"] == auth.admin_username
    assert entries[0]["old_values"]["product_line_codes"] == [auth.other_line_code]
    assert entries[0]["new_values"]["product_line_codes"] == []


async def test_auth_19_stale_admin_page_cannot_restore_removed_factory(auth_committed):
    auth = auth_committed
    path = f"{USERS}/{auth.viewer_id}"
    both = [str(auth.factory_id), str(auth.other_factory_id)]
    primary = [str(auth.factory_id)]
    data(await auth.api.patch(path, headers=auth.admin, json={"factory_ids": both}))
    first = await account(auth)
    stale = await account(auth, headers=auth.second_admin)
    assert set(first["factory_scope"]["accessible_factory_ids"]) == set(both)
    assert stale == first
    # Two submitted forms originate from the same snapshot.
    expected_version = stale.get("version", stale.get("updated_at", 1))
    data(await auth.api.patch(
        path, headers=auth.admin, json={"factory_ids": primary, "expected_version": expected_version},
    ))
    competing = await auth.api.patch(
        path, headers=auth.second_admin, json={
            "display_name": "第二位管理员的旧表单",
            "factory_ids": stale["factory_scope"]["accessible_factory_ids"],
            "expected_version": expected_version,
        },
    )
    latest = await account(auth)
    assert competing.status_code in {409, 412}, (
        f"旧表单 HTTP {competing.status_code}，现有工厂范围为 {latest['factory_scope']['accessible_factory_ids']}"
    )
    assert latest["factory_scope"]["accessible_factory_ids"] == primary
    assert latest["display_name"] == first["display_name"]


async def test_auth_19_audit_insert_failure_rolls_back_then_can_retry(auth_committed):
    auth = auth_committed
    path = f"{USERS}/{auth.viewer_id}"
    before = await account(auth)
    payload = {
        "role_key": auth.engineer_role_key,
        "factory_ids": [str(auth.factory_id), str(auth.other_factory_id)],
    }
    await auth.db.execute(text("ALTER TABLE audit_logs ADD CONSTRAINT gate_block_audit CHECK (false)"))
    await auth.db.commit()
    refused = await auth.api.patch(path, headers=auth.admin, json=payload)
    assert refused.is_server_error, refused.text
    assert await account(auth) == before
    assert await account_audit(auth) == []

    await auth.db.execute(text("ALTER TABLE audit_logs DROP CONSTRAINT gate_block_audit"))
    await auth.db.commit()
    restored = data(await auth.api.patch(path, headers=auth.admin, json=payload))
    assert restored["role_key"] == auth.engineer_role_key
    assert set(restored["factory_scope"]["accessible_factory_ids"]) == set(payload["factory_ids"])
    assert len(await account_audit(auth)) == 1


async def test_auth_19_replaying_the_same_grant_keeps_one_audit_event(auth_committed):
    auth = auth_committed
    headers = auth.admin | {"Idempotency-Key": str(uuid4())}
    payload = {"factory_ids": [str(auth.factory_id), str(auth.other_factory_id)]}
    first = data(await auth.api.patch(f"{USERS}/{auth.viewer_id}", headers=headers, json=payload))
    second = data(await auth.api.patch(f"{USERS}/{auth.viewer_id}", headers=headers, json=payload))
    assert first["factory_scope"] == second["factory_scope"]
    assert len(await account_audit(auth)) == 1, "重放同一保存应复用已有授权审计"


async def test_auth_19_concurrent_demotion_and_deletion_preserve_an_active_admin(auth_committed):
    auth = auth_committed
    changed = await asyncio.gather(
        auth.api.patch(
            f"{USERS}/{auth.second_admin_id}", headers=auth.admin, json={"role_key": auth.viewer_role_key},
        ),
        auth.api.delete(f"{USERS}/{auth.admin_id}", headers=auth.second_admin),
    )
    assert sum(response.is_success for response in changed) == 1, [(r.status_code, r.text) for r in changed]
    assert not any(response.is_server_error for response in changed)

    admins = await auth.db.scalars(
        select(User.user_id)
        .join(RoleDefinition, RoleDefinition.id == User.role_id)
        .where(RoleDefinition.role_key == "admin", User.is_active.is_(True))
    )
    assert len(admins.all()) == 1


async def test_auth_20_old_session_reads_ningbo_only_while_granted(auth_case):
    auth = auth_case
    local = await inspection(auth, auth.factory_id, auth.other_line_code, "C1125")
    remote = await inspection(auth, auth.other_factory_id, auth.other_factory_line, "N1118")
    other_before = data(await auth.api.get(ME, headers=auth.engineer))
    path = f"{USERS}/{auth.viewer_id}"
    factory = str(auth.factory_id)
    other_factory = str(auth.other_factory_id)
    tags = {"factory_id": other_factory}

    assert (await auth.api.get(f"{IQC}/{remote}", headers=auth.viewer)).status_code in {403, 404}
    assert data(await auth.api.get(f"{IQC}/{local}", headers=auth.viewer))["lot_no"] == "C1125"
    data(await auth.api.patch(path, headers=auth.admin, json={"factory_ids": [factory, other_factory]}))
    data(await auth.api.post(
        f"/api/admin/users/{auth.viewer_id}/product-lines", headers=auth.admin,
        json={"product_line_code": auth.other_factory_line},
    ))
    configured = await account(auth)
    assert line_codes(configured) == {auth.other_line_code, auth.other_factory_line}
    granted = data(await auth.api.get(ME, headers=auth.viewer))
    assert set(granted["factory_scope"]["accessible_factory_ids"]) == {factory, other_factory}
    assert data(await auth.api.get(f"{IQC}/{remote}", headers=auth.viewer, params=tags))["lot_no"] == "N1118"
    remote_list = data(await auth.api.get(IQC, headers=auth.viewer, params=tags))
    assert {row["inspection_id"] for row in remote_list["items"]} == {remote}
    assert remote_list["total"] == 1

    data(await auth.api.patch(path, headers=auth.admin, json={"factory_ids": [factory]}))
    assert (await auth.api.get(f"{IQC}/{remote}", headers=auth.viewer, params=tags)).status_code in {403, 404}
    local_list = data(await auth.api.get(IQC, headers=auth.viewer))
    assert {row["inspection_id"] for row in local_list["items"]} == {local}
    assert data(await auth.api.get(ME, headers=auth.engineer)) == other_before
    revoked = data(await auth.api.get(ME, headers=auth.viewer))
    assert line_codes(revoked) == {auth.other_line_code}, "撤销宁波后，当前账号范围仍保留宁波产线"
    assert await account_audit(auth)


async def test_auth_20_group_totals_recompute_after_manager_factory_revocation(auth_case):
    auth = auth_case
    path = "/api/group/dashboard"
    for factory, line in (
        (auth.factory_id, auth.line),
        (auth.factory_id, auth.other_line_code),
        (auth.other_factory_id, auth.other_factory_line),
    ):
        auth.db.add(CAPAEightD(
            factory_id=factory, product_line_code=line, document_no=f"8D-AUTH-{uuid4().hex[:10]}",
            title="门禁质量问题", status="D4_ROOT_CAUSE", severity="serious", created_by=auth.engineer_id,
        ))
    await auth.db.flush()
    assert (await auth.api.get(path, headers=auth.viewer)).status_code == 403
    before = data(await auth.api.get(path, headers=auth.manager))
    data(await auth.api.patch(
        f"{USERS}/{auth.manager_id}", headers=auth.admin, json={"factory_ids": [str(auth.factory_id)]},
    ))
    after = data(await auth.api.get(path, headers=auth.manager))
    assert {row["factory_id"] for row in after["factories"]} == {str(auth.factory_id)}
    admin = data(await auth.api.get(path, headers=auth.admin))
    admin_counts = {
        row["factory_id"]: row["open_capa_count"] for row in admin["factories"]
    }
    assert admin_counts[str(auth.factory_id)] == 2
    assert admin_counts[str(auth.other_factory_id)] == 1
    assert (before["totals"]["open_capa_count"], after["totals"]["open_capa_count"]) == (2, 1)


async def test_auth_17_refresh_and_logout_respect_the_browser_tenant(auth_tenants):
    first, second = auth_tenants
    api = first.api
    local = {"X-Tenant-ID": first.viewer["X-Tenant-ID"]}
    remote = {"X-Tenant-ID": second.viewer["X-Tenant-ID"]}
    credentials = {"username": first.viewer_username, "password": first.password}
    pair = data(await api.post("/api/auth/login", headers=local, json=credentials))
    token = {"refresh_token": pair["refresh_token"]}
    auth = {"Authorization": "Bearer " + pair["access_token"]}
    assert (await api.get(ME, headers=auth | local)).status_code == 200
    assert (await api.get(ME, headers=auth | remote)).status_code == 403
    assert (await api.post("/api/auth/refresh", headers=remote, json=token)).status_code == 401
    assert (await api.post("/api/auth/logout", headers=remote, json=token)).status_code == 204
    rotated = data(await api.post("/api/auth/refresh", headers=local, json=token))
    fresh = {"Authorization": "Bearer " + rotated["access_token"]}
    assert (await api.get(ME, headers=fresh | local)).status_code == 200
    logout = await api.post("/api/auth/logout", headers=local, json={"refresh_token": rotated["refresh_token"]})
    assert logout.status_code == 204
    for bearer in (auth, fresh):
        assert (await api.get(ME, headers=bearer | local)).status_code == 401
    assert (await api.get(ME, headers=second.viewer)).status_code == 200
