import uuid

import pytest
from sqlalchemy import update

from app.core.permissions import PermissionLevel
from app.models.role import RolePermission


@pytest.mark.asyncio
@pytest.mark.parametrize("module,path", [
    ("planning", "control-plans/{id}"),
    ("supplier", "suppliers/{id}"),
    ("supplier", "suppliers/{id}/certifications/{cert}"),
    ("spc", "spc/inspection-characteristics/{id}"),
])
async def test_edit_required_before_existing_record_lookup(db, admin_client, admin_user, module, path):
    url = "/api/" + path.format(id=uuid.uuid4(), cert=uuid.uuid4())
    for level, expected in [(PermissionLevel.CREATE, 403), (PermissionLevel.EDIT, 404)]:
        await db.execute(update(RolePermission).where(RolePermission.role_id == admin_user.role_id,
                         RolePermission.module == module).values(permission_level=level))
        for response in (await admin_client.put(url, json={}), await admin_client.delete(url)):
            assert response.status_code == expected, response.text
