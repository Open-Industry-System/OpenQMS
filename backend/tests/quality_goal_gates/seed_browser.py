"""Load the PV-42 quality goal and its IQC evidence into a dedicated E2E database."""

import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.config import settings
from app.core.permissions import Module, PermissionLevel
from app.database import async_session
from app.models.iqc_inspection import IqcInspection
from app.models.product_line import ProductLine
from app.models.quality_goal import QualityGoal
from app.models.role import RolePermission
from app.models.supplier import Supplier
from app.models.user import User
from app.seed_e2e_constants import E2E_PRODUCT_LINE
from app.services import quality_goal_results
from app.services.quality_goal_service import IQC_METRIC

OTHER_LINE = "QG-E2E-OTHER-LINE"
JUDGED_AT = datetime(2026, 11, 28, 10, 30, tzinfo=UTC)
APPROVED_AT = datetime(2026, 10, 30, 8, tzinfo=UTC)


async def upsert(db, model, condition, values):
    row = await db.scalar(select(model).where(condition))
    if row is None:
        row = model(**values)
        db.add(row)
    else:
        for field, value in values.items():
            setattr(row, field, value)
    await db.flush()
    return row


async def seed_inspections(db, line, engineer, manager):
    supplier_number = "SUP-QG-E2E-PV42"
    supplier = await upsert(
        db, Supplier, (Supplier.factory_id == line.factory_id) & (Supplier.supplier_no == supplier_number),
        {"supplier_no": supplier_number, "factory_id": line.factory_id, "name": "PV-42 密封圈验收供方",
         "short_name": "PV-42 供方", "status": "approved", "created_by": manager.user_id},
    )

    async def inspect(suffix, lot, result, *, parent=None):
        number = f"IQC-QG-E2E-{suffix}"
        judged = result != "pending"
        occurred_at = JUDGED_AT + timedelta(hours=1) if parent is not None else JUDGED_AT
        return await upsert(
            db, IqcInspection, IqcInspection.inspection_no == number,
            {"inspection_no": number, "supplier_id": supplier.supplier_id, "product_line_code": line.code,
             "factory_id": line.factory_id, "part_no": "OR-PV42", "part_name": "PV-42 外购密封圈",
             "lot_no": lot, "lot_qty": 500, "sample_qty": 80,
             "status": "judged" if judged else "pending", "inspection_result": result,
             "defect_qty": 2 if result in {"rejected", "concession"} else 0,
             "inspection_date": occurred_at.date(), "created_at": occurred_at,
             "inspected_by": engineer.user_id, "judged_by": manager.user_id if judged else None,
             "judged_at": occurred_at if judged else None, "re_inspection": parent is not None,
             "parent_inspection_id": parent.inspection_id if parent is not None else None},
        )

    for index in range(1, 49):
        await inspect(f"PASS-{index:02d}", f"QG-PV42-{index:02d}", "accepted")
    rejected = await inspect("L1120", "L1120", "rejected")
    await inspect("L1120-RETEST", "L1120", "accepted", parent=rejected)
    await inspect("CONCESSION", "QG-PV42-C", "concession")
    await inspect("PENDING", "QG-PV42-P", "pending")


async def seed():
    if not settings.E2E_MODE or settings.TENANT_MODE != "single":
        raise RuntimeError("Use a dedicated single-tenant E2E database for the quality goal cases.")
    async with async_session() as db:
        line = await db.get(ProductLine, E2E_PRODUCT_LINE["code"])
        engineer = await db.scalar(select(User).where(User.username == "engineer"))
        manager = await db.scalar(select(User).where(User.username == "manager"))
        viewer = await db.scalar(select(User).where(User.username == "viewer"))
        if line is None or engineer is None or manager is None or viewer is None:
            raise RuntimeError("Run app.seed_e2e before loading the quality goal cases.")

        for user, permission in ((viewer, PermissionLevel.VIEW), (engineer, PermissionLevel.EDIT)):
            await upsert(
                db, RolePermission,
                (RolePermission.role_id == user.role_id) & (RolePermission.module == Module.QUALITY_GOAL),
                {"role_id": user.role_id, "module": Module.QUALITY_GOAL, "permission_level": permission},
            )
        await upsert(db, ProductLine, ProductLine.code == OTHER_LINE,
                     {"code": OTHER_LINE, "name": "质量目标同厂其他产品线", "factory_id": line.factory_id})

        shared = {"factory_id": line.factory_id, "period": "月度", "unit": "%", "target_value": "≥98%"}
        parent = await upsert(
            db, QualityGoal, QualityGoal.doc_no == "QG-E2E-PV42-ROOT",
            shared | {"doc_no": "QG-E2E-PV42-ROOT", "name": "PV-42 公司级来料目标", "level": 1,
                      "owner_id": manager.user_id, "status": "active", "approved_by": manager.user_id,
                      "approved_at": APPROVED_AT},
        )
        fixtures = (
            ("ACTIVE", "PV-42 来料批次合格率", "active", "96%", line.code, engineer),
            ("BOUND", "PV-42 等值验收指标", "active", "98%", line.code, engineer),
            ("DRAFT", "PV-42 未共享目标草稿", "draft", None, line.code, manager),
            ("PENDING", "PV-42 待审批目标", "pending", None, line.code, engineer),
            ("UNASSIGN", "PV-42 他人负责目标", "active", "97%", line.code, manager),
            ("OTHER", "PV-42 同厂未授权目标", "active", "99%", OTHER_LINE, manager),
            ("EXPORT", "PV-42 正式导出目标", "active", "96%", line.code, engineer),
        )
        tracked = []
        for suffix, name, status, actual, line_code, owner in fixtures:
            number = f"QG-E2E-PV42-{suffix}"
            goal = await upsert(
                db, QualityGoal, QualityGoal.doc_no == number,
                shared | {"doc_no": number, "name": name, "level": 2, "product_line_code": line_code,
                          "parent_id": parent.goal_id, "status": status, "actual_value": actual,
                          "owner_id": owner.user_id, "approved_by": manager.user_id if status == "active" else None,
                          "approved_at": APPROVED_AT if status == "active" else None,
                          "data_source_formula": IQC_METRIC if suffix in {"ACTIVE", "EXPORT"} else None},
            )
            if suffix == "ACTIVE":
                tracked.append(goal)

        await seed_inspections(db, line, engineer, manager)
        await db.commit()
        for goal in tracked:
            await quality_goal_results.calculate(db, goal, "2026-11", datetime(2026, 11, 30, 16, tzinfo=UTC), manager.user_id, [line.code])


if __name__ == "__main__":
    asyncio.run(seed())
