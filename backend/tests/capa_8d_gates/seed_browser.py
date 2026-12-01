"""Load the PV-42 8D acceptance cases into a dedicated E2E database."""

import asyncio
from datetime import UTC, date, datetime

from sqlalchemy import select

from app.config import settings
from app.database import async_session
from app.models.capa import CAPAEightD
from app.models.capa_d3 import CapaD3ContainmentSnapshot, CapaD3ImpactReport, CapaD3ImportRun
from app.models.product_line import ProductLine
from app.models.role import UserProductLine
from app.models.user import User
from app.seed_e2e_constants import E2E_PRODUCT_LINE, LATERAL_PL_SRC


async def seed_containment_without_execution(db, report, engineer):
    run = await db.scalar(select(CapaD3ImportRun).where(
        CapaD3ImportRun.capa_id == report.report_id, CapaD3ImportRun.is_current.is_(True),
    ))
    if run is not None:
        return
    completed = datetime(2026, 11, 16, 8, tzinfo=UTC)
    sources = {
        "inventory": [{"lot_no": "L1120", "material_code": "OR-PV42", "quantity": 500, "unit": "pcs"}],
        "shipment": [],
        "iqc": [{"lot_no": "L1120", "part_no": "OR-PV42", "sample_qty": 80, "defect_qty": 2}],
        "spc": [],
    }
    run = CapaD3ImportRun(
        capa_id=report.report_id, factory_id=report.factory_id, imported_by=engineer.user_id,
        is_current=True, status="completed", completed_at=completed, imported_types=list(sources),
        analysis_context={"lot_no": "L1120"},
    )
    db.add(run)
    await db.flush()
    db.add_all([
        CapaD3ContainmentSnapshot(
            run_id=run.run_id, factory_id=report.factory_id, snapshot_type=kind, payload=payload,
            record_count=len(payload), imported_by=engineer.user_id,
        ) for kind, payload in sources.items()
    ])
    db.add(CapaD3ImpactReport(
        run_id=run.run_id, factory_id=report.factory_id, generated_by=engineer.user_id,
        status="done", is_current=True, completed_at=completed, llm_available=True,
        batches=[{"lot_no": "L1120", "material_code": "OR-PV42"}],
        impact_qty={"inventory": 500, "in_transit": 0, "shipped": 0}, customer_impact=[], time_window={},
        risk_floor="medium", risk_level="medium", risk_explanation="500 件待隔离，发运记录核实为零",
    ))


async def seed():
    if not settings.E2E_MODE or settings.TENANT_MODE != "single":
        raise RuntimeError("Use a dedicated single-tenant E2E database for the 8D acceptance cases.")
    async with async_session() as db:
        line = await db.get(ProductLine, E2E_PRODUCT_LINE["code"])
        engineer = await db.scalar(select(User).where(User.username == "engineer"))
        manager = await db.scalar(select(User).where(User.username == "manager"))
        lateral_line = await db.get(ProductLine, LATERAL_PL_SRC)
        if line is None or engineer is None or manager is None or lateral_line is None:
            raise RuntimeError("Run app.seed_e2e before loading the 8D acceptance cases.")
        lateral_grant = await db.scalar(select(UserProductLine.id).where(
            UserProductLine.user_id == manager.user_id, UserProductLine.product_line_code == lateral_line.code,
        ))
        if lateral_grant is None:
            db.add(UserProductLine(user_id=manager.user_id, product_line_code=lateral_line.code))
        outside_code = "8D-E2E-OTHER-LINE"
        if await db.get(ProductLine, outside_code) is None:
            db.add(ProductLine(code=outside_code, name="同厂其他产品线", factory_id=line.factory_id))
            await db.flush()
        team = [{"name": "林艳", "role": "负责人", "user_id": str(engineer.user_id)}]
        problem = "PV-42 泵体密封圈 OR-PV42 B 版 L1120，500 件抽样 80 件，2 件外径超差。"
        closed_evidence = {
            "d3_interim": "L1120 隔离 500 件，分选合格 498 件，2 件报废。",
            "d4_root_cause": "定位销磨损造成错模，换模后漏做首件外径检查。",
            "d5_correction": "更换定位销，并把换模首件外径记录纳入控制计划。",
            "d6_verification": "3 个独立制造批，每批 80 件，外径零超差，已核对首件实测。",
            "d7_prevention": "更新 PFMEA 和控制计划，交接点检。",
            "d8_closure": "批准关闭，周敏复核。",
        }
        for suffix, status, overrides in (
            ("D1", "D1_TEAM", {"d1_team": []}),
            ("D3", "D3_INTERIM", {"d3_interim": "计划隔离 L1120，尚待核对现场执行凭证。"}),
            ("PENDING", "D8_APPROVAL_PENDING", closed_evidence | {"d8_closure": None}),
            ("CLOSED", "D8_CLOSURE", closed_evidence),
            ("OTHER-LINE", "D1_TEAM", {"product_line_code": outside_code}),
        ):
            number = f"8D-E2E-PV42-{suffix}"
            report = await db.scalar(select(CAPAEightD).where(CAPAEightD.document_no == number))
            values = {
                "factory_id": line.factory_id, "product_line_code": line.code,
                "created_by": engineer.user_id, "title": "PV-42 泵体密封圈外径超差", "severity": "serious",
                "status": status, "d1_team": team, "d2_description": problem, "d3_interim": None,
                "d4_root_cause": None, "d5_correction": None, "d6_verification": None,
                "d7_prevention": None, "d8_closure": None, "due_date": date(2026, 11, 25),
            } | overrides
            if report is None:
                report = CAPAEightD(document_no=number, **values)
                db.add(report)
                await db.flush()
            else:
                for name, value in values.items():
                    setattr(report, name, value)
            if suffix == "D3":
                await seed_containment_without_execution(db, report, engineer)
        await db.commit()


if __name__ == "__main__":
    asyncio.run(seed())
