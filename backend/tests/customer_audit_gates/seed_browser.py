"""Load the PV-42 audit scenarios into a dedicated, initialized E2E database."""

import asyncio
from datetime import UTC, date, datetime

from sqlalchemy import delete, select

from app.config import settings
from app.database import async_session
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition
from app.models.user import User
from app.seed_e2e_constants import E2E_PRODUCT_LINE

AUDIT_DATE = date(2026, 11, 16)
CONFIRMED = datetime(2026, 11, 28, 9, tzinfo=UTC)
SCOPE = "PV-42 B / OP20 换模首件检查和成品放行"
CRITERIA = "A-PV-2026 第 2 版"
FIRST_ARTICLE = "F01 抽查 5 次换模，2 次缺首件记录"
WORK_INSTRUCTIONS = "F02 现场使用的检验指导书仍为第 1 版"
OBSERVATION = "O01 交接班时展示当班检查责任人"


def attachment(name):
    return {"file_name": name, "file_url": f"https://evidence.example.test/customer-audit/{name}"}


async def seed():
    if not settings.E2E_MODE or settings.TENANT_MODE != "single":
        raise RuntimeError("Use a dedicated single-tenant database with E2E_MODE enabled.")
    async with async_session() as db:
        line = await db.get(ProductLine, E2E_PRODUCT_LINE["code"])
        engineer = await db.scalar(select(User).where(User.username == "engineer"))
        customer_role = await db.scalar(select(RoleDefinition).where(RoleDefinition.role_key == "customer_qe"))
        if line is None or engineer is None or customer_role is None:
            raise RuntimeError("Run app.seed_e2e before seeding the customer audit cases.")
        engineer.role_id = customer_role.id
        engineer.legacy_role = customer_role.role_key

        outside_code = "CA-E2E-OTHER-LINE"
        if await db.get(ProductLine, outside_code) is None:
            db.add(ProductLine(code=outside_code, name="客户审核其他产线", factory_id=line.factory_id))
        program_no = "AP-E2E-PV42-CUSTOMER"
        program = await db.scalar(select(AuditProgram).where(AuditProgram.program_no == program_no))
        if program is None:
            program = AuditProgram(
                program_no=program_no, program_year=2026, audit_type="customer", scope=SCOPE,
                criteria=CRITERIA, status="active", factory_id=line.factory_id,
                product_line_code=line.code, created_by=engineer.user_id,
            )
            db.add(program)
        await db.flush()

        for label, status in (
            ("OPEN", "in_progress"), ("RECEIPT", "in_progress"), ("CLOSED", "completed"),
            ("OTHER-LINE", "in_progress"),
        ):
            number = f"CA-E2E-PV42-{label}"
            plan = await db.scalar(select(AuditPlan).where(AuditPlan.plan_no == number))
            values = {
                "program_id": program.program_id, "factory_id": line.factory_id,
                "product_line_code": outside_code if label == "OTHER-LINE" else line.code,
                "audit_category": "customer", "customer_name": "客户 A", "customer_type": "OEM",
                "audit_scope": SCOPE, "audit_criteria": CRITERIA, "audit_mode": "on_site",
                "planned_date": AUDIT_DATE, "actual_date": AUDIT_DATE, "status": status,
                "lead_auditor": engineer.user_id, "created_by": engineer.user_id,
                "customer_confirmation_doc": [attachment("PV42-closeout.pdf")] if label == "CLOSED" else [],
            }
            if plan is None:
                plan = AuditPlan(plan_no=number, **values)
                db.add(plan)
                await db.flush()
            else:
                for field, value in values.items():
                    setattr(plan, field, value)
            await db.execute(delete(AuditFinding).where(AuditFinding.audit_id == plan.audit_id))

            closed = label == "CLOSED"
            finding_scope = {
                "audit_id": plan.audit_id, "factory_id": plan.factory_id,
                "created_by": engineer.user_id, "due_date": date(2026, 11, 25),
            }
            db.add(AuditFinding(
                **finding_scope, clause_ref="OP20-01", finding_type="major_nc", description=FIRST_ARTICLE,
                status="closed" if closed else "in_progress", customer_confirmed=closed,
                customer_confirmation_date=CONFIRMED.date() if closed else None,
                customer_confirmation_attachments=[attachment("F01-v2-confirmation.pdf")] if closed else [],
                closed_at=CONFIRMED if closed else None,
            ))
            if label in {"OPEN", "CLOSED"}:
                db.add_all([
                    AuditFinding(
                        **finding_scope, clause_ref="OP20-02", finding_type="minor_nc",
                        description=WORK_INSTRUCTIONS, status="closed", customer_confirmed=True,
                        customer_confirmation_date=CONFIRMED.date(), closed_at=CONFIRMED,
                        customer_confirmation_attachments=[attachment("F02-v1-confirmation.pdf")],
                    ),
                    AuditFinding(
                        **(finding_scope | {"due_date": None}), clause_ref="OP20-03", finding_type="observation",
                        description=OBSERVATION, status="closed" if closed else "open",
                        closed_at=CONFIRMED if closed else None,
                    ),
                ])
        await db.commit()


if __name__ == "__main__":
    asyncio.run(seed())
