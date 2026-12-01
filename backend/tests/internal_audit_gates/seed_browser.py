"""Load the PV-42 internal audit into an initialized, dedicated E2E database."""

import asyncio
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import delete, select

from app.config import settings
from app.core.permissions import Module, PermissionLevel
from app.database import async_session
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram
from app.models.capa import CAPAEightD
from app.models.factory import UserFactory
from app.models.product_line import ProductLine
from app.models.role import RolePermission, UserProductLine
from app.models.user import User
from app.seed_e2e_constants import E2E_PRODUCT_LINE

AUDIT_DATE = date(2026, 11, 30)
SCOPE = "PV-42 B / OP20 换模首件与放行"
CRITERIA = "CP-PV42 V2 / WI-OP20 V2"
CHECKS = [
    {"item_no": "1", "clause": "CP-PV42 V2", "question": "OP20 白班首件和交接班抽查",
     "result": "符合", "evidence": "DAY-OP20-01", "note": "已抽查白班与交接"},
    {"item_no": "2", "clause": "WI-OP20 V2", "question": "OP20 夜班换模首件补审",
     "result": "", "evidence": "", "note": "夜班待补审"},
]


async def seed():
    if not settings.E2E_MODE or settings.TENANT_MODE != "single":
        raise RuntimeError("Use a dedicated single-tenant E2E database for the internal audit cases.")
    async with async_session() as db:
        line = await db.get(ProductLine, E2E_PRODUCT_LINE["code"])
        engineer = await db.scalar(select(User).where(User.username == "engineer"))
        manager = await db.scalar(select(User).where(User.username == "manager"))
        if line is None or engineer is None or manager is None:
            raise RuntimeError("Run app.seed_e2e before loading the internal audit cases.")
        qualified = {"is_auditor": True, "qualifications": ["process"], "annual_audit_count": 2,
                     "last_qualification_date": (date.today() - timedelta(days=20)).isoformat()}
        engineer.auditor_info = qualified
        manager.auditor_info = qualified
        grant = await db.scalar(select(RolePermission).where(
            RolePermission.role_id == engineer.role_id, RolePermission.module == Module.AUDIT,
        ))
        if grant is None:
            db.add(RolePermission(role_id=engineer.role_id, module=Module.AUDIT, permission_level=PermissionLevel.EDIT))
        else:
            grant.permission_level = PermissionLevel.EDIT

        wrong = await db.scalar(select(User).where(User.username == "ia-system-only-fixture"))
        if wrong is None:
            wrong = User(username="ia-system-only-fixture", display_name="仅体系审核资格", password_hash="fixture",
                         role_id=engineer.role_id, legacy_role=engineer.legacy_role, factory_id=line.factory_id)
            db.add(wrong)
            await db.flush()
            db.add_all([
                UserFactory(user_id=wrong.user_id, factory_id=line.factory_id),
                UserProductLine(user_id=wrong.user_id, product_line_code=line.code),
            ])
        wrong.auditor_info = qualified | {"qualifications": ["system"]}

        outside_code = "IA-E2E-OTHER-LINE"
        if await db.get(ProductLine, outside_code) is None:
            db.add(ProductLine(code=outside_code, name="内审其他产品线", factory_id=line.factory_id))
        program = await db.scalar(select(AuditProgram).where(AuditProgram.program_no == "AP-E2E-IA-PV42"))
        if program is None:
            program = AuditProgram(
                program_no="AP-E2E-IA-PV42", program_year=2026, audit_type="process", status="active",
                scope=SCOPE, criteria=CRITERIA, factory_id=line.factory_id,
                product_line_code=line.code, created_by=manager.user_id,
            )
            db.add(program)
        capa = await db.scalar(select(CAPAEightD).where(CAPAEightD.document_no == "8D-E2E-IA-PV42"))
        if capa is None:
            capa = CAPAEightD(
                document_no="8D-E2E-IA-PV42", title="PV-42 夜班首件检查整改", status="D8_CLOSURE",
                severity="serious", product_line_code=line.code, factory_id=line.factory_id,
                d2_description="IA-F01 夜班首件记录缺失", d8_closure="夜班三次换模复核通过", created_by=engineer.user_id,
            )
            db.add(capa)
        await db.flush()

        for suffix, state, lead in (
            ("ACTIVE", "in_progress", engineer), ("CLOSE-BLOCK", "in_progress", engineer),
            ("UNQUALIFIED", "planned", wrong), ("QUALIFIED", "planned", manager),
            ("CLOSED", "completed", engineer), ("OTHER-LINE", "planned", engineer),
        ):
            number = f"IA-E2E-PV42-{suffix}"
            plan = await db.scalar(select(AuditPlan).where(AuditPlan.plan_no == number))
            checklist = CHECKS
            if suffix == "CLOSED":
                checklist = [CHECKS[0], CHECKS[1] | {"result": "符合", "evidence": "NIGHT-OP20-01", "note": "夜班补审已完成"}]
            values = {
                "audit_category": "internal", "program_id": program.program_id, "factory_id": line.factory_id,
                "product_line_code": outside_code if suffix == "OTHER-LINE" else line.code,
                "audit_scope": SCOPE if suffix != "CLOSE-BLOCK" else SCOPE + " / 待补审",
                "audit_criteria": CRITERIA, "planned_date": AUDIT_DATE,
                "actual_date": None if state == "planned" else AUDIT_DATE, "status": state,
                "lead_auditor": lead.user_id, "created_by": engineer.user_id, "checklist": checklist,
            }
            if plan is None:
                plan = AuditPlan(plan_no=number, **values)
                db.add(plan)
                await db.flush()
            else:
                for field, value in values.items():
                    setattr(plan, field, value)
            await db.execute(delete(AuditFinding).where(AuditFinding.audit_id == plan.audit_id))
            if state == "planned":
                continue
            for key, grade, summary, status in (
                ("IA-F01", "major_nc", "夜班 5 次换模中 2 次缺首件记录", "in_progress"),
                ("IA-F02", "minor_nc", "现场使用旧版检查表", "closed"),
                ("IA-O01", "observation", "交接板可增加检查责任人标识", "open"),
            ):
                closed = state == "completed" or status == "closed"
                db.add(AuditFinding(
                    audit_id=plan.audit_id, factory_id=plan.factory_id, clause_ref=CRITERIA,
                    finding_type=grade, description=f"{key} {summary}", created_by=engineer.user_id,
                    due_date=date(2026, 12, 5) if grade != "observation" else None,
                    status="closed" if closed else status,
                    closed_at=datetime(2026, 12, 5, 8, tzinfo=UTC) if closed else None,
                    capa_ref_id=capa.report_id if state == "completed" and grade == "major_nc" else None,
                ))
        await db.commit()


if __name__ == "__main__":
    asyncio.run(seed())
