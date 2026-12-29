import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import update
from starlette.requests import Request

from app.models.erp import ERPConnection
from app.models.mes import MESConnection
from app.models.role import RolePermission
from app.services.ingest_auth import authenticate
from app.services.platform_login_limiter import login_key


def _request(identity, token):
    return Request({"type": "http", "client": ("127.0.0.1", 8000),
                    "headers": [(b"x-connection-id", str(identity).encode()), (b"x-api-key", token.encode())]})


@pytest.mark.asyncio
@pytest.mark.parametrize("module,model", [("erp", ERPConnection), ("mes", MESConnection)])
async def test_rotate_and_revoke(admin_client, admin_user, db, module, model):
    legacy = "w" * 43
    conn = model(name="rotation", connector_type="mock", factory_id=admin_user.factory_id,
                 product_line_code="DC-DC-100", created_by=admin_user.user_id,
                 config={"auth_config": {"api_key_hash": login_key(legacy)}})
    db.add(conn)
    await db.flush()
    base = f"/api/{module}/connections"
    path = f"{base}/{conn.connection_id}"
    for key in ["inbound_api_key", "api_key_hash"]:
        config = {"auth_config": {key: "v2:" + login_key(legacy)}}
        create = await admin_client.post(base, json={"name": "blocked", "connector_type": "mock",
                                        "product_line_code": "DC-DC-100", "config": config})
        assert create.status_code == 400, create.text
        assert (await admin_client.put(path, json={"config": config})).status_code == 400
    db.info["tenant_binding"] = SimpleNamespace(tenant_id=uuid.uuid4())
    with pytest.raises(HTTPException) as unversioned:
        await authenticate(_request(conn.connection_id, legacy), db, model)
    assert unversioned.value.status_code == 401
    for _ in range(2):
        response = await admin_client.post(path + "/rotate-inbound-key")
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        with pytest.raises(HTTPException) as denied:
            await authenticate(_request(conn.connection_id, legacy), db, model)
        assert denied.value.status_code == 401
        token = response.json()["inbound_api_key"]
        assert token != legacy and len(token) == 43 and token not in str(conn.config)
        assert await authenticate(_request(conn.connection_id, token), db, model) is conn
        await db.refresh(conn)
        detail = await admin_client.get(path)
        assert detail.status_code == 200 and token not in detail.text and "api_key_hash" not in detail.text
        legacy = token
    await db.execute(update(RolePermission).where(RolePermission.role_id == admin_user.role_id,
                     RolePermission.module == module).values(permission_level=3))
    assert (await admin_client.post(path + "/rotate-inbound-key")).status_code == 403


@pytest.mark.asyncio
async def test_unknown_ids_share_failure_budget_across_requests(db):
    # Separate limiter transactions survive request rollback and process boundaries.
    db.info["tenant_binding"] = SimpleNamespace(tenant_id=uuid.uuid4())
    for i in range(11):
        with pytest.raises(HTTPException) as denied:
            await authenticate(_request(uuid.uuid4(), "invalid"), db, ERPConnection)
        assert denied.value.status_code == (401 if i < 10 else 429)
    db.info["tenant_binding"] = SimpleNamespace(tenant_id=uuid.uuid4())
    with pytest.raises(HTTPException) as other:
        await authenticate(_request(uuid.uuid4(), "invalid"), db, ERPConnection)
    assert other.value.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("module,model", [("erp", ERPConnection), ("mes", MESConnection)])
async def test_failed_window_never_locks_out_valid_ingestion(admin_client, admin_user, db, module, model):
    from app.services.ingest_auth import issue_key

    conn = model(name="admission", connector_type="mock", factory_id=admin_user.factory_id,
                 product_line_code="DC-DC-100", created_by=admin_user.user_id, config={})
    db.add(conn)
    await db.flush()
    token = issue_key(conn, db, admin_user.user_id)
    await db.flush()
    await db.refresh(conn)
    db.info["tenant_binding"] = SimpleNamespace(tenant_id=uuid.uuid4())
    headers = {"X-Connection-Id": str(conn.connection_id), "X-API-Key": "invalid"}
    body = ({"data_type": "materials", "connection_id": str(conn.connection_id),
             "items": [{"external_id": "material-a", "material_code": "M-101", "name": "part"}]}
            if module == "erp" else {"data_type": "production_order", "order_no": "MO-101"})
    path = f"/api/{module}/ingest"
    for _ in range(10):
        assert (await admin_client.post(path, headers=headers, json=body)).status_code == 401
    blocked = await admin_client.post(path, headers=headers, json=body)
    assert blocked.status_code == 429 and blocked.headers["retry-after"] == "60"
    valid = await admin_client.post(path, headers={**headers, "X-API-Key": token}, json=body)
    assert valid.status_code == 200, valid.text
    saved = valid.json()["results"][0] if module == "erp" else valid.json()
    assert saved["status"] == "success"
    assert (await admin_client.post(path, headers=headers, json=body)).status_code == 429
    conn.is_active = False
    await db.flush()
    inactive = await admin_client.post(path, headers={**headers, "X-API-Key": token}, json=body)
    assert inactive.status_code == 429
