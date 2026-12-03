"""Load the PV-42 audit scenarios into a dedicated, initialized E2E database."""

import asyncio
from datetime import UTC, date, datetime

from sqlalchemy import delete, select

from app.config import settings
from app.database import async_session
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram
from app.models.customer_quality import Customer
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


def completed_report_evidence(number, approver_id):
    return {
        "reports": [
            {"version": 1, "attachment": attachment(f"{number}-初版.pdf"),
             "customer_conclusion": "findings_issued", "actual_scope": SCOPE},
            {"version": 2, "attachment": attachment(f"{number}-修订版.pdf"),
             "customer_conclusion": "findings_issued", "actual_scope": SCOPE},
        ],
        "report_status": "report_recorded",
        "customer_conclusion": "findings_issued",
        "report_confirmations": [{
            "decision": "final_report_accepted", "confirmer_name": "客户 A 审核员",
            "confirmation_date": CONFIRMED.date().isoformat(),
            "attachments": [attachment(f"{number}-结案函.pdf")],
        }],
        "closure": {"number": f"{number}-CLOSE", "approved_by": str(approver_id), "closed_at": CONFIRMED.isoformat()},
    }


def completed_finding_evidence(number, assignee_id):
    version = 2 if number == "F01" else 1
    implementation = "OP20-更改后首件检查表" if number == "F01" else "OP20-现场新版指导书"
    verification = [
        {"record_reference": f"FA-PV42-C0{index}", "changeover_id": f"OP20-C0{index}", "outer_diameter_mm": value}
        for index, value in enumerate((42.01, 42.00, 41.99), 1)
    ]
    return {
        "assignee_id": str(assignee_id),
        "effectiveness_status": "passed",
        "current_submitted_version": version,
        "remediation": {"implementation_evidence": [{"reference": implementation, "process_step": "OP20"}]},
        "verifications": [{"result": "passed", "records": verification}],
        "submissions": [{
            "version": version, "delivery_status": "delivered",
            "evidence_references": [implementation, *(row["record_reference"] for row in verification)],
        }],
        "confirmation_history": [{
            "evidence_version": version, "decision": "corrective_action_accepted",
            "confirmer_name": "客户 A 审核员", "confirmation_date": CONFIRMED.date().isoformat(),
            "attachments": [attachment(f"{number}-V{version}-确认函.pdf")],
        }],
    }


async def seed():
    if not settings.E2E_MODE or settings.TENANT_MODE != "single":
        raise RuntimeError("Use a dedicated single-tenant database with E2E_MODE enabled.")
    async with async_session() as db:
        line = await db.get(ProductLine, E2E_PRODUCT_LINE["code"])
        engineer = await db.scalar(select(User).where(User.username == "engineer"))
        manager = await db.scalar(select(User).where(User.username == "manager"))
        customer_role = await db.scalar(select(RoleDefinition).where(RoleDefinition.role_key == "customer_qe"))
        if line is None or engineer is None or manager is None or customer_role is None:
            raise RuntimeError("Run app.seed_e2e before seeding the customer audit cases.")
        engineer.role_id = customer_role.id
        engineer.legacy_role = customer_role.role_key

        customer = await db.scalar(select(Customer).where(
            Customer.customer_code == "CA-E2E-A", Customer.factory_id == line.factory_id,
        ))
        if customer is None:
            customer = Customer(
                customer_code="CA-E2E-A", name="客户 A", factory_id=line.factory_id, created_by=engineer.user_id,
            )
            db.add(customer)
            await db.flush()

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
                "customer_id": customer.customer_id, "customer_report_no": number,
                "audit_scope": SCOPE, "audit_criteria": CRITERIA, "audit_mode": "on_site",
                "planned_date": AUDIT_DATE, "actual_date": AUDIT_DATE, "status": status,
                "lead_auditor": engineer.user_id, "created_by": engineer.user_id,
                "customer_confirmation_doc": [attachment("PV42-closeout.pdf")] if label == "CLOSED" else [],
                "customer_audit_data": completed_report_evidence(number, manager.user_id) if label == "CLOSED" else {},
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
            major_evidence = completed_finding_evidence("F01", engineer.user_id) if closed else {}
            if label == "OPEN":
                major_evidence = {
                    "assignee_id": str(engineer.user_id), "current_submitted_version": 1,
                    "submissions": [{"version": 1, "delivery_status": "delivered", "evidence_references": [
                        "FA-PV42-C01", "FA-PV42-C02", "FA-PV42-C03-result-only",
                    ]}],
                    "confirmation_history": [{
                        "evidence_version": 1, "decision": "supplement_required",
                        "confirmer_name": "客户 A 审核员", "confirmation_date": CONFIRMED.date().isoformat(),
                        "missing_evidence": ["第 3 次换模的首件外径实测记录"],
                        "attachments": [attachment("F01-v1-补件函.pdf")],
                    }],
                }
            db.add(AuditFinding(
                **finding_scope, clause_ref="OP20-01", finding_type="major_nc", description=FIRST_ARTICLE,
                customer_finding_no="F01", customer_audit_data=major_evidence,
                corrective_action="换模放行前记录首件外径" if closed else None,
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
                        customer_finding_no="F02", customer_audit_data=completed_finding_evidence("F02", engineer.user_id),
                        corrective_action="替换指导书并验证现场版本",
                        customer_confirmation_date=CONFIRMED.date(), closed_at=CONFIRMED,
                        customer_confirmation_attachments=[attachment("F02-v1-confirmation.pdf")],
                    ),
                    AuditFinding(
                        **(finding_scope | {"due_date": None}), clause_ref="OP20-03", finding_type="observation",
                        description=OBSERVATION, status="closed" if closed else "open",
                        customer_finding_no="O01", correction="已评估，记录交接责任人" if closed else None,
                        closed_at=CONFIRMED if closed else None,
                    ),
                ])
        await db.commit()


if __name__ == "__main__":
    asyncio.run(seed())
