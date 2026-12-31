"""Supplement the workbench fixtures in a dedicated account-access E2E database."""

import asyncio

from sqlalchemy import delete, select

from app.database import async_session
from app.models.erp import ERPConnection
from app.models.factory import Factory, UserFactory
from app.models.product_line import ProductLine
from app.models.role import UserProductLine
from app.models.user import User
from tests.account_access_gates.production_sample import seed_trace
from tests.quality_workbench_gates.seed_browser import fixture_id
from tests.quality_workbench_gates.seed_browser import seed as seed_workbench


async def seed() -> None:
    # The workbench seed first enforces single-tenant E2E mode.
    await seed_workbench()
    async with async_session() as db:
        viewer = (await db.scalars(select(User).where(User.username == "viewer"))).one()
        if not await db.scalar(select(ERPConnection.connection_id).where(
            ERPConnection.factory_id == fixture_id("SZ"), ERPConnection.name == "Trace ERPConnection",
        )):
            engineer = await db.scalar(select(User.user_id).where(User.username == "engineer"))
            await seed_trace(db, fixture_id("SZ"), "WB-E2E-PV", engineer)
        inactive_factory = fixture_id("AUTH-BLOCKED")
        await db.merge(Factory(
            id=inactive_factory, code="AUTH-E2E-BLOCKED", name="停用工厂", is_active=False,
        ))
        await db.flush()
        await db.merge(ProductLine(
            code="AUTH-E2E-RETIRED", name="停用产品线", factory_id=fixture_id("SZ"), is_active=False,
        ))
        await db.merge(ProductLine(
            code="AUTH-E2E-BLOCKED-LN", name="停用工厂下的产线", factory_id=inactive_factory, is_active=True,
        ))

        for suffix, factories, lines in (
            ("empty", (), ()),
            ("factory", ("SZ",), ()),
            ("revoke", ("SZ", "NB"), ("CTRL", "SEAL")),
            ("grant", ("SZ",), ("CTRL",)),
        ):
            username = f"auth_e2e_{suffix}"
            user_id = fixture_id(username)
            await db.merge(User(
                user_id=user_id,
                username=username,
                display_name=username,
                password_hash=viewer.password_hash,
                role_id=viewer.role_id,
                legacy_role=viewer.legacy_role,
                is_active=True,
                factory_id=fixture_id(factories[0]) if factories else None,
            ))
            await db.flush()
            await db.execute(delete(UserFactory).where(UserFactory.user_id == user_id))
            await db.execute(delete(UserProductLine).where(UserProductLine.user_id == user_id))
            for factory in factories:
                db.add(UserFactory(user_id=user_id, factory_id=fixture_id(factory)))
            for line in lines:
                db.add(UserProductLine(user_id=user_id, product_line_code=f"WB-E2E-{line}"))
        await db.commit()


if __name__ == "__main__":
    asyncio.run(seed())
