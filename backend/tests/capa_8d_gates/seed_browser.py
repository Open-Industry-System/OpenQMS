"""Load the PV-42 8D acceptance cases into a dedicated E2E database."""

import asyncio
from datetime import UTC, date, datetime
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select

from app.config import settings
from app.database import async_session
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD, CapaRootCauseVerification
from app.models.capa_d3 import CapaD3ContainmentSnapshot, CapaD3Execution, CapaD3ImpactReport, CapaD3ImportRun
from app.models.product_line import ProductLine
from app.models.role import UserProductLine
from app.models.user import User
from app.seed_e2e import _seed_pending_outcome_prerequisites
from app.seed_e2e_constants import E2E_PRODUCT_LINE, LATERAL_PL_SRC


async def seed_stage_prerequisites(db, report, engineer, *, actions_saved: bool):
    actions = []
    for kind, cause, action in (
        ("occurrence", "定位销磨损造成错模", "更换定位销"),
        ("escape", "换模后漏做首件外径检查", "启用换模首件外径检查"),
    ):
        verification_id = uuid5(NAMESPACE_URL, f"{report.report_id}:root:{kind}")
        if await db.get(CapaRootCauseVerification, verification_id) is None:
            db.add(CapaRootCauseVerification(
                verification_id=verification_id, capa_id=report.report_id, factory_id=report.factory_id,
                root_cause_text=cause, method="reproduction", result="已复现异常并核对实测结果",
                is_verified=True, conclusion="passed", verified_by=engineer.user_id,
                verified_at=datetime(2026, 11, 17, 8, tzinfo=UTC),
                evidence_attachments=[{"cause_type": kind, "reference": f"PV42-D4-{kind}"}],
            ))
        if actions_saved:
            actions.append({
                "action_id": str(uuid5(NAMESPACE_URL, f"{report.report_id}:action:{kind}")),
                "verification_id": str(verification_id), "cause": cause, "owner_id": str(engineer.user_id),
                "description": action, "planned_date": "2026-11-18", "process_step": "OP20 换模",
                "verification_method": "核对换模后的独立批次及首件外径实测",
                "created_by": str(engineer.user_id), "created_at": "2026-11-17T09:00:00+00:00",
            })
    report.gate_evidence = {
        "lot_no": "L1120", "part_no": "OR-PV42", "part_revision": "B", "corrective_actions": actions,
    }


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
        analysis_context={
            "lot_no": "L1120", "source_scope_version": 1, "product_line_code": report.product_line_code,
        },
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
        batches=[{"lot_no": "L1120", "material_code": "OR-PV42",
                  "qty_by_status": {"inventory": [{"qty": 500, "unit": "pcs"}]}}],
        impact_qty={"inventory": [{"qty": 500, "unit": "pcs"}], "in_transit": [], "shipped": []},
        customer_impact=[], time_window={},
        risk_floor="medium", risk_level="medium", risk_explanation="500 件待隔离，发运记录核实为零",
    ))


async def seed_formal_evidence(db, report, engineer, manager):
    if report.closure_version:
        return
    await seed_containment_without_execution(db, report, engineer)
    await db.flush()
    impact = await db.scalar(select(CapaD3ImpactReport).join(
        CapaD3ImportRun, CapaD3ImportRun.run_id == CapaD3ImpactReport.run_id,
    ).where(CapaD3ImportRun.capa_id == report.report_id, CapaD3ImpactReport.is_current.is_(True)))
    db.add(CapaD3Execution(
        report_id=impact.report_id, factory_id=report.factory_id, executed_by=engineer.user_id,
        source="manual", measure_text="现场已核对隔离与分选记录", result_status="completed",
        evidence_refs=[{"lot_no": "L1120", "isolated_qty": 500, "sorted_conforming": 498,
                        "scrapped": 2, "reference": "PV42-D3-L1120"}],
    ))
    actions = []
    for kind, root, action in (
        ("occurrence", "定位销磨损造成错模", "更换定位销"),
        ("escape", "换模后漏做首件外径检查", "换模后登记首件外径"),
    ):
        verification_id = uuid5(NAMESPACE_URL, f"{report.report_id}:root:{kind}")
        db.add(CapaRootCauseVerification(
            verification_id=verification_id, capa_id=report.report_id, factory_id=report.factory_id,
            root_cause_text=root, method="reproduction", result="已按实测复核", is_verified=True,
            conclusion="passed", verified_by=engineer.user_id,
            evidence_attachments=[{"cause_type": kind, "reference": f"PV42-D4-{kind}"}],
        ))
        actions.append({
            "action_id": str(uuid5(NAMESPACE_URL, f"{report.report_id}:action:{kind}")),
            "verification_id": str(verification_id), "owner_id": str(engineer.user_id), "description": action,
        })
    report.gate_evidence = {
        "lot_no": "L1120", "part_no": "OR-PV42", "part_revision": "B", "closure_version": 1,
        "corrective_actions": actions,
        "effectiveness_verifications": [{
            "result": "passed", "implemented_at": "2026-11-18T08:00:00+00:00",
            "implementation_references": ["PV42-工装点检", "PV42-换模首件表"],
            "criteria": {"minimum_lots": 3, "minimum_sample_per_lot": 80,
                         "max_nonconforming_per_lot": 0, "diameter_lower_mm": 41.95, "diameter_upper_mm": 42.05},
            "lots": [{
                "lot_no": f"PV42-VB{number}", "spec_revision": "B",
                "measured_at": f"2026-11-{20 + number}T08:00:00+00:00", "sample_qty": 80,
                "nonconforming_qty": 0, "first_article_diameter_mm": diameter,
                "reference": f"PV42-D6-{number}",
            } for number, diameter in enumerate((41.98, 42.01, 42.02), 1)],
        }],
    }
    db.add(AuditLog(
        table_name="capa_eightd", record_id=report.report_id, action="D8_APPROVED",
        operated_by=manager.user_id, factory_id=report.factory_id,
        operated_at=datetime(2026, 11, 26, 8, tzinfo=UTC),
        changed_fields={"new_status": "D8_CLOSURE", "closure_version": 1, "conclusion": report.d8_closure},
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
            ("D1", "D1_TEAM", {"d1_team": [], "gate_evidence": {
                "lot_no": "L1120", "part_no": "OR-PV42", "part_revision": "B",
                "sources": [{"kind": "internal_incident", "document_no": "PV42-L1120", "evidence_ref": "PV42-OP20"}],
            }}),
            ("D3", "D3_INTERIM", {"d3_interim": "计划隔离 L1120，尚待核对现场执行凭证。"}),
            ("D4", "D4_ROOT_CAUSE", {"d3_interim": closed_evidence["d3_interim"]}),
            ("D4-VERIFIED", "D4_ROOT_CAUSE", {
                "d3_interim": closed_evidence["d3_interim"], "d4_root_cause": closed_evidence["d4_root_cause"],
            }),
            ("D5", "D5_CORRECTION", {
                "d3_interim": closed_evidence["d3_interim"], "d4_root_cause": closed_evidence["d4_root_cause"],
            }),
            ("D6", "D6_VERIFICATION", {
                "d3_interim": closed_evidence["d3_interim"], "d4_root_cause": closed_evidence["d4_root_cause"],
                "d5_correction": closed_evidence["d5_correction"],
            }),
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
            if suffix in {"D4-VERIFIED", "D5", "D6"}:
                await seed_stage_prerequisites(db, report, engineer, actions_saved=suffix == "D6")
            if suffix == "PENDING":
                await _seed_pending_outcome_prerequisites(db, report, engineer.user_id)
            if suffix == "CLOSED":
                await seed_formal_evidence(db, report, engineer, manager)
        await db.commit()


if __name__ == "__main__":
    asyncio.run(seed())
