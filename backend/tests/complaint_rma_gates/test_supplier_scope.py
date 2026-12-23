"""Supplier complaint lists obey the live employee's factory and product-line grants."""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, update

from app.core.permissions import Module, PermissionLevel
from app.models.factory import Factory, UserFactory
from app.models.role import RolePermission, UserProductLine
from app.models.supplier import Supplier
from app.models.user import User

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]
BASE = "/api/customer-complaints/by-supplier"


async def get(case, supplier=None, headers=None, **params):
    return await case.api.get(
        f"{BASE}/{supplier or case.supplier_id}", headers=headers or case.engineer, params=params,
    )


def ids(response):
    assert response.status_code == 200, response.text
    return [row["complaint_id"] for row in response.json()]


async def test_supplier_list_is_scoped_before_paging(cq_case):
    case = cq_case
    supplier = UUID(case.supplier_id)
    visible = await case.add_complaint(supplier_id=supplier)
    other = await case.add_complaint(supplier_id=supplier, product_line_code=case.other_line_code)
    await case.add_complaint(supplier_id=supplier, factory_id=UUID(case.other_factory_id))
    await case.add_complaint()
    assert ids(await get(case, headers=case.viewer)) == [str(visible.complaint_id)]
    assert ids(await get(case, headers=case.other_line)) == [str(other.complaint_id)]
    assert ids(await get(case, page_size=1, page=2)) == []


async def test_supplier_list_multi_factory_selection_and_hidden_supplier(cq_case):
    case = cq_case
    remote = UUID(case.other_factory_id)
    third = Factory(code=uuid4().hex[:12], name="Unassigned")
    case.db.add_all([
        third, UserFactory(user_id=case.engineer_id, factory_id=remote),
        UserProductLine(user_id=case.engineer_id, product_line_code=case.other_factory_line_code),
    ])
    await case.db.flush()

    async def supplier_at(factory_id):
        row = Supplier(
            supplier_no=uuid4().hex, name="Gasket", short_name=uuid4().hex, factory_id=factory_id,
            status="approved", created_by=case.manager_id,
        )
        case.db.add(row)
        await case.db.flush()
        return row.supplier_id

    supplier = await supplier_at(remote)
    hidden = await supplier_at(third.id)
    visible = await case.add_complaint(
        supplier_id=supplier, factory_id=remote, product_line_code=case.other_factory_line_code,
    )
    # Historical cross-factory associations must not leak, even with a visible supplier.
    await case.add_complaint(supplier_id=supplier, factory_id=UUID(case.factory_id))
    await case.add_complaint(supplier_id=supplier, factory_id=third.id)
    await case.add_complaint(supplier_id=hidden, factory_id=third.id)
    assert ids(await get(case, supplier)) == [str(visible.complaint_id)]
    assert ids(await get(case, supplier, factory_id=remote)) == [str(visible.complaint_id)]
    assert (await get(case, supplier, factory_id=case.factory_id)).status_code == 404
    assert (await get(case, hidden)).status_code == 404
    assert (await get(case, uuid4())).status_code == 404


async def test_supplier_list_respects_line_and_module_revocation(cq_case):
    case = cq_case
    await case.add_complaint(supplier_id=UUID(case.supplier_id))
    await case.db.execute(delete(UserProductLine).where(UserProductLine.user_id == case.engineer_id))
    assert ids(await get(case)) == []
    user = await case.db.get(User, case.engineer_id)
    await case.db.execute(update(RolePermission).where(
        RolePermission.role_id == user.role_id, RolePermission.module == Module.CUSTOMER_QUALITY,
    ).values(permission_level=PermissionLevel.NONE))
    assert (await get(case)).status_code == 403


async def test_supplier_list_bounded_stable_pages(cq_case):
    case = cq_case
    # PostgreSQL now() is shared across all inserts in this transaction.
    keys = {
        str((await case.add_complaint(supplier_id=UUID(case.supplier_id))).complaint_id) for _ in range(21)
    }
    first = ids(await get(case))
    assert len(first) == 20
    assert first == ids(await get(case, page=1, page_size=20))
    all_rows = first + ids(await get(case, page=2))
    assert all_rows == sorted(keys, reverse=True)
    assert ids(await get(case, page_size=100)) == all_rows


@pytest.mark.parametrize("params", [{"page": 0}, {"page": 2_147_483_648}, {"page_size": 0}, {"page_size": 101}])
async def test_supplier_list_rejects_invalid_paging(cq_case, params):
    assert (await get(cq_case, **params)).status_code == 422
