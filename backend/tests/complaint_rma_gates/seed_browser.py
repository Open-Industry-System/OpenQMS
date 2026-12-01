"""Seed deterministic CQ browser data after running app.seed_e2e."""

import asyncio
from datetime import UTC, date, datetime

from sqlalchemy import select

from app.config import settings
from app.database import async_session
from app.models.customer_quality import Customer, CustomerComplaint, RMARecord
from app.models.product_line import ProductLine
from app.models.user import User
from app.seed_e2e_constants import E2E_PRODUCT_LINE

LOT = "PV42-P1102"
REPORTED = date(2026, 11, 6)
CLOSED = datetime(2026, 11, 23, 9, tzinfo=UTC)


async def seed():
    if not settings.E2E_MODE or settings.TENANT_MODE == "production":
        raise RuntimeError("Run this fixture with E2E_MODE enabled on the dedicated browser test database.")
    async with async_session() as db:
        line = await db.get(ProductLine, E2E_PRODUCT_LINE["code"])
        author = await db.scalar(select(User).where(User.username == "engineer"))
        if line is None or author is None:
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
        for label, state in (
            ("OPEN", "open"), ("PENDING", "action_pending"), ("READY-TO-CLOSE", "action_pending"), ("CLOSED", "closed"),
        ):
            number = f"RMA-E2E-PV42-{label}"
            rma = await db.scalar(select(RMARecord).where(RMARecord.rma_no == number))
            received = label in {"READY-TO-CLOSE", "CLOSED"}
            values = scope | {
                "complaint_id": complaints[label].complaint_id if label in complaints else None,
                "return_qty": 3, "defect_type": "泵体渗漏", "status": state,
                "received_date": date(2026, 11, 10) if received else None,
                "closed_at": CLOSED if label == "CLOSED" else None,
                "responsibility": "internal" if received else None,
                "analysis_result": {"READY-TO-CLOSE": "保压试验复现渗漏", "CLOSED": "三件复现渗漏"}.get(label),
                "corrective_action": "两件报废、一件受控留样" if label == "CLOSED" else None,
            }
            if rma is None:
                db.add(RMARecord(rma_no=number, **values))
            else:
                for field, value in values.items():
                    setattr(rma, field, value)
        await db.commit()


if __name__ == "__main__":
    asyncio.run(seed())
