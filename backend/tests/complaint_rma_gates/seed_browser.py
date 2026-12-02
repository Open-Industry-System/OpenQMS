"""Seed deterministic CQ browser data after running app.seed_e2e."""

import asyncio
import json
from datetime import UTC, date, datetime
from pathlib import Path

from sqlalchemy import select

from app.config import settings
from app.database import async_session
from app.models.audit import AuditLog
from app.models.customer_quality import Customer, CustomerComplaint, RMARecord
from app.models.product_line import ProductLine
from app.models.user import User
from app.schemas.rma_evidence import RMAAuthorizationRequest
from app.seed_e2e_constants import E2E_PRODUCT_LINE
from app.services.rma_evidence_service import stage_authorization, workflow

LOT = "PV42-P1102"
REPORTED = date(2026, 11, 6)
CLOSED = datetime(2026, 11, 30, 6, tzinfo=UTC)


async def seed():
    if not settings.E2E_MODE or settings.TENANT_MODE == "production":
        raise RuntimeError("Run this fixture with E2E_MODE enabled on the dedicated browser test database.")
    async with async_session() as db:
        line = await db.get(ProductLine, E2E_PRODUCT_LINE["code"])
        author = await db.scalar(select(User).where(User.username == "engineer"))
        approver = await db.scalar(select(User).where(User.username == "admin"))
        if line is None or author is None or approver is None:
            raise RuntimeError("Run app.seed_e2e before adding the complaint and RMA cases.")
        customer = await db.scalar(select(Customer).where(Customer.customer_code == "CQ-PV42-E2E"))
        if customer is None:
            customer = Customer(
                customer_code="CQ-PV42-E2E", name="客户 A · PV-42 验收", factory_id=line.factory_id,
                created_by=author.user_id, contact_email="quality-pv42@example.test",
            )
            db.add(customer)
            await db.flush()
        scope = {
            "factory_id": line.factory_id, "product_line_code": line.code, "customer_id": customer.customer_id,
            "product_id": "PV-42-B", "batch_no": LOT, "created_by": author.user_id, "assignee_id": author.user_id,
        }
        complaints = {}
        for label, state in (("OPEN", "open"), ("RESPONDED", "responded"), ("CLOSED", "closed")):
            number = f"CQ-E2E-PV42-{label}"
            complaint = await db.scalar(select(CustomerComplaint).where(CustomerComplaint.complaint_no == number))
            values = scope | {
                "category": "function", "severity": "严重", "defect_desc": f"{LOT} PV-42 泵体渗漏",
                "received_date": REPORTED, "impact_qty": 4, "status": state,
                "has_rma": label in {"OPEN", "CLOSED"}, "closed_at": CLOSED if label == "CLOSED" else None,
                "preliminary_response": "已排查并记录待核对序列号" if label != "OPEN" else None,
                "root_cause": "密封件装配偏位" if label == "CLOSED" else None,
                "corrective_action": "确认装配工装并验证后续产品" if label == "CLOSED" else None,
            }
            if complaint is None:
                complaint = CustomerComplaint(complaint_no=number, **values)
                db.add(complaint)
            else:
                for field, value in values.items():
                    setattr(complaint, field, value)
            complaints[label] = complaint
        await db.flush()
        closed_rma = None
        for label, state in (
            ("OPEN", "open"), ("PENDING", "action_pending"), ("READY-TO-CLOSE", "action_pending"), ("CLOSED", "closed"),
        ):
            number = f"RMA-E2E-PV42-{label}"
            rma = await db.scalar(select(RMARecord).where(RMARecord.rma_no == number))
            received = label in {"READY-TO-CLOSE", "CLOSED"}
            values = scope | {
                "complaint_id": complaints[label].complaint_id if label in complaints else None,
                "return_qty": 4 if label == "CLOSED" else 3, "defect_type": "泵体渗漏", "status": state,
                "received_date": date(2026, 11, 10) if received else None,
                "closed_at": CLOSED if label == "CLOSED" else None,
                "responsibility": "supplier" if label == "CLOSED" else "internal" if received else None,
                "analysis_result": {"READY-TO-CLOSE": "保压试验复现渗漏", "CLOSED": "三件复现渗漏"}.get(label),
                "corrective_action": "两件报废、一件受控留样" if label == "CLOSED" else None,
            }
            if rma is None:
                rma = RMARecord(rma_no=number, **values)
                db.add(rma)
                await db.flush()
            else:
                for field, value in values.items():
                    setattr(rma, field, value)
            if label == "OPEN" and workflow(rma).authorization is None:
                stage_authorization(db, rma, RMAAuthorizationRequest(
                    method="physical_return", reason="客户与工厂已核对三个待分析的 PV-42 样件",
                    authorized_qty=3, serial_numbers=["PV42-0201", "PV42-0202", "PV42-0203"],
                    receiving_address="A 工厂客户退货隔离仓", valid_until=date(2026, 12, 30),
                ), approver.user_id)
            if label == "CLOSED":
                closed_rma = rma
        await seed_archived_closeout(db, complaints["CLOSED"], closed_rma, customer, approver.user_id)
        await db.commit()


async def seed_archived_closeout(db, complaint, rma, customer, approver_id):
    reference = Path(__file__).parent / "fixtures" / "pv42_closeout_reference.json"
    facts = json.loads(reference.read_text())
    facts["结案"][0].update({
        "客户编号": customer.customer_code, "工厂": str(complaint.factory_id), "产品线": complaint.product_line_code,
        "料号": complaint.product_id, "客诉单号": complaint.complaint_no, "RMA单号": rma.rma_no,
    })
    facts["退货授权"][0]["RMA单号"] = rma.rma_no
    facts["关联整改"][0]["问题来源"] = complaint.complaint_no
    facts["关联整改"][1]["问题来源"] = rma.rma_no
    for table, record_id, document_no, kind in (
        ("customer_complaints", complaint.complaint_id, complaint.complaint_no, "客诉"),
        ("rma_records", rma.rma_id, rma.rma_no, "RMA"),
    ):
        present = await db.scalar(select(AuditLog.log_id).where(
            AuditLog.table_name == table, AuditLog.record_id == record_id, AuditLog.action == "CLOSEOUT_EVIDENCE_RECORDED",
        ).limit(1))
        if present:
            continue
        for category, rows in facts.items():
            if category == "结案":
                rows = [rows[0] | {"单号": document_no, "类型": kind}]
            db.add(AuditLog(
                table_name=table, record_id=record_id, factory_id=complaint.factory_id, operated_by=approver_id,
                action="CLOSEOUT_EVIDENCE_RECORDED", changed_fields={"category": category, "records": rows},
            ))


if __name__ == "__main__":
    asyncio.run(seed())
