"""Offline single-tenant upgrade. No credential is accepted as an argument or printed."""
import argparse
import asyncio
import uuid

from sqlalchemy import select

from app.config import settings
from app.database import async_session
from app.models.audit import AuditLog
from app.models.system_setting import SystemSetting
from app.services.ai_credentials import PREFIX, SECRET_FIELDS, seal, unseal


async def migrate(db, *, clear: bool = False) -> int:
    if settings.TENANT_MODE != "single" or clear != settings.AI_RELAY_ONLY:
        raise ValueError("Use encrypt for standalone deployments and clear for relay-only deployments")
    rows = (await db.scalars(select(SystemSetting).where(
        SystemSetting.key.in_(SECRET_FIELDS),
    ).order_by(SystemSetting.key).with_for_update())).all()
    updates = []
    for row in rows:
        if not row.value:
            continue
        if clear:
            updates.append((row, ""))
        elif row.value.startswith(PREFIX):
            unseal(row.key, row.value)
        else:
            updates.append((row, seal(row.key, row.value)))
    if updates:
        for row, value in updates:
            row.value = value
        db.add(AuditLog(
            table_name="system_settings", record_id=uuid.UUID(int=0), action="UPDATE",
            changed_fields={row.key: "<cleared>" if clear else "<encrypted>" for row, _ in updates},
        ))
    return len(updates)


async def main(clear: bool):
    async with async_session.begin() as db:
        count = await migrate(db, clear=clear)
    print(f"Updated {count} provider credential fields.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["encrypt", "clear"])
    try:
        asyncio.run(main(parser.parse_args().action == "clear"))
    except Exception:
        raise SystemExit("Migration failed. Check deployment mode and encryption key.") from None
