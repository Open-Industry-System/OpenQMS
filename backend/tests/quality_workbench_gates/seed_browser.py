"""Seed the approved workbench example in a dedicated single-tenant E2E DB."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import delete, select

from app.config import settings
from app.core.permissions import Module, PermissionLevel
from app.database import async_session
from app.models.capa import CAPAEightD
from app.models.factory import Factory, UserFactory
from app.models.iqc_inspection import IqcInspection
from app.models.management_review import ManagementReview, ReviewOutput
from app.models.management_review_report import ReviewReport
from app.models.product_line import ProductLine
from app.models.role import RolePermission, UserProductLine
from app.models.supplier import Supplier, SupplierSCAR
from app.models.user import User

PLANTS = {"SZ": "苏州工厂", "NB": "宁波工厂"}
LINES = (("PV", "泵阀产品线", "SZ"), ("CTRL", "控制组件产品线", "SZ"), ("SEAL", "密封件产品线", "NB"))
PLATFORM_ROLES = {"engineer": ("PV",), "viewer": ("CTRL",), "manager": ("PV", "SEAL"), "admin": ("PV", "CTRL", "SEAL")}
JUDGMENT = datetime(2026, 11, 20, 1, 30, tzinfo=UTC)
TASK = "验证 L1120 密封圈整改后的首件检验"
SHARED_RESULT = "控制组件线 C1125 检验结果已共享"


def fixture_id(label):
    return uuid5(NAMESPACE_URL, f"openqms/e2e/workbench/{label}")


async def set_actor_scope(db, accounts, lines):
    for actor, allowed_lines in PLATFORM_ROLES.items():
        user = accounts[actor]
        user.factory_id = fixture_id("SZ")
        await db.execute(delete(UserFactory).where(UserFactory.user_id == user.user_id))
        await db.execute(delete(UserProductLine).where(UserProductLine.user_id == user.user_id))
        for line in allowed_lines:
            db.add(UserProductLine(user_id=user.user_id, product_line_code=lines[line].code))
        for factory in {lines[line].factory_id for line in allowed_lines}:
            db.add(UserFactory(user_id=user.user_id, factory_id=factory))

        for module in (Module.DASHBOARD, Module.CAPA, Module.IQC, Module.SUPPLIER, Module.MANAGEMENT_REVIEW, Module.GROUP):
            if module == Module.GROUP and actor in {"viewer", "engineer"}:
                level = PermissionLevel.NONE
            elif actor == "admin":
                level = PermissionLevel.ADMIN
            else:
                level = PermissionLevel.VIEW
            grant = await db.scalar(select(RolePermission).where(
                RolePermission.role_id == user.role_id,
                RolePermission.module == module,
            ))
            if grant is None:
                db.add(RolePermission(role_id=user.role_id, module=module, permission_level=level))
            elif grant.permission_level < level or module == Module.GROUP:
                grant.permission_level = level


async def seed_quality_sources(db, lines, accounts):
    engineer, manager = accounts["engineer"], accounts["manager"]
    today = datetime.now(UTC).date()
    for key, line in lines.items():
        lot = {"PV": "L1120", "CTRL": "C1125", "SEAL": "N1118"}[key]
        supplier_id = fixture_id(f"supplier-{key}")
        scope = {"factory_id": line.factory_id, "product_line_code": line.code}
        await db.merge(Supplier(supplier_id=supplier_id, supplier_no=f"SUP-WB-E2E-{key}",
                                name=f"WB-E2E {line.name}供应商", short_name=f"WB-{key}",
                                factory_id=line.factory_id, product_scope=line.code,
                                created_by=engineer.user_id, status="approved"))
        await db.flush()
        capa_id = fixture_id(f"capa-{key}")
        await db.merge(CAPAEightD(report_id=capa_id, document_no=f"8D-WB-E2E-{key}",
                                 title=f"{lot} 异常跟进", status="D4_ROOT_CAUSE", d2_description=f"批次 {lot}",
                                 due_date=today + timedelta(days=-4 if key == "PV" else 4),
                                 created_by=engineer.user_id, supplier_id=supplier_id, **scope))
        await db.flush()
        for suffix, result, timestamp in (("CURRENT", "rejected", JUDGMENT),
                                          ("OLDER", "rejected", JUDGMENT - timedelta(days=31))):
            if key != "PV" and suffix == "OLDER":
                continue
            await db.merge(IqcInspection(inspection_id=fixture_id(f"iqc-{key}-{suffix}"),
                                         inspection_no=f"IQC-WB-E2E-{key}-{suffix}", supplier_id=supplier_id,
                                         lot_no=lot, part_no=f"WB-{key}", lot_qty=500, sample_qty=32,
                                         defect_qty=3, defect_description=f"{lot} 批次 3 件外形超差",
                                         inspection_date=timestamp.date(), inspected_by=engineer.user_id,
                                         judged_at=timestamp, judged_by=manager.user_id, status="judged",
                                         inspection_result=result, linked_capa_id=capa_id, **scope))
        await db.flush()
        if key == "CTRL":
            continue
        for label, status in (("ACTIVE", "pending_approval" if key == "PV" else "open"),
                              ("DRAFT", "draft"), ("CLOSED", "closed")):
            await db.merge(SupplierSCAR(scar_id=fixture_id(f"scar-{key}-{label}"),
                                        scar_no=f"SCAR-WB-E2E-{key}-{label}", supplier_id=supplier_id,
                                        source_type="iqc", source_id=fixture_id(f"iqc-{key}-CURRENT"),
                                        description=f"{lot} 来料整改", status=status, issued_by=engineer.user_id,
                                        issued_date=JUDGMENT.date() if status != "draft" else None,
                                        closed_date=JUDGMENT.date() if status == "closed" else None, **scope))


async def seed_review_actions(db, lines, accounts):
    manager = accounts["manager"]
    for key, source, description, assigned_to in (
        ("PV", "pv-review", TASK, accounts["engineer"]),
        ("CTRL", "shared-review", SHARED_RESULT, accounts["admin"]),
    ):
        line = lines[key]
        review_id = fixture_id(source)
        await db.merge(ManagementReview(review_id=review_id, doc_no=f"MR-WB-E2E-{key}",
                                        title=description, review_date=date(2026, 11, 26),
                                        actual_date=date(2026, 11, 26), status="closed", report_status="final",
                                        factory_id=line.factory_id, product_line_code=line.code,
                                        chair_person_id=manager.user_id, created_by=manager.user_id,
                                        meeting_minutes=description))
        await db.flush()
        signed_at = datetime(2026, 11, 26, 9, tzinfo=UTC)
        await db.merge(ReviewReport(
            report_id=fixture_id(f"{source}-signed-report"), review_id=review_id, version_no=1,
            content={"executive_summary": description}, created_by=manager.user_id, finalized_by=manager.user_id,
            finalized_at=signed_at, created_at=signed_at, updated_at=signed_at,
        ))
        workflow = {
            "workbench": {"shares": {str(accounts["viewer"].user_id): {"summary": description}}},
        } if key == "CTRL" else None
        await db.merge(ReviewOutput(output_id=fixture_id(f"{source}-action"), review_id=review_id,
                                    factory_id=line.factory_id, category="improvement_opportunity",
                                    status="in_progress" if key == "PV" else "verified", description=description,
                                    responsible_id=assigned_to.user_id, due_date=date(2026, 12, 8), workflow_data=workflow))


async def seed():
    if not settings.E2E_MODE or settings.TENANT_MODE != "single":
        raise RuntimeError("Use a dedicated single-tenant E2E database for the workbench cases.")
    async with async_session() as db:
        users = (await db.scalars(select(User).where(User.username.in_(PLATFORM_ROLES)))).all()
        accounts = {user.username: user for user in users}
        if accounts.keys() != PLATFORM_ROLES.keys():
            raise RuntimeError("Run app.seed_e2e before loading the workbench cases.")
        for code, name in PLANTS.items():
            await db.merge(Factory(id=fixture_id(code), code=f"WB-E2E-{code}", name=f"WB-E2E {name}", is_active=True))
        await db.flush()
        lines = {}
        for key, name, plant in LINES:
            lines[key] = await db.merge(ProductLine(code=f"WB-E2E-{key}", name=name, factory_id=fixture_id(plant), is_active=True))
        await db.flush()
        await set_actor_scope(db, accounts, lines)
        await seed_quality_sources(db, lines, accounts)
        await seed_review_actions(db, lines, accounts)
        await db.commit()


if __name__ == "__main__":
    asyncio.run(seed())
