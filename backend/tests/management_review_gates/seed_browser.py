"""Load management-review browser fixtures into a dedicated single-tenant E2E database."""

import asyncio
from datetime import UTC, date, datetime
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import delete, select

from app.config import settings
from app.core.permissions import Module, PermissionLevel
from app.database import async_session
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram
from app.models.iqc_inspection import IqcInspection
from app.models.management_review import ManagementReview, ReviewOutput
from app.models.management_review_report import ReviewReport
from app.models.product_line import ProductLine
from app.models.quality_goal import QualityGoal
from app.models.role import RolePermission
from app.models.user import User
from app.schemas.management_review import ReviewOutputResponse
from app.seed_e2e_constants import E2E_PRODUCT_LINE
from tests.quality_goal_gates.seed_browser import seed_inspections

PREFIX = "MR-E2E-PV42"
OTHER_LINE = "MR-E2E-OTHER-LINE"
DUE_DATE = date(2026, 12, 18)
MEETING_DATE = date(2026, 12, 8)
SIGN_TIME = datetime(2026, 12, 8, 9, 30, tzinfo=UTC)
INTERNAL_MINUTES = "内部纪要：PV-42 供应商费率仅供评审小组使用。"
OPEN_ACTION = "验证 L1120 密封圈整改后的首件检验"
OTHER_ACTION = "审定 PV-42 测量工位新增资源"


def fixture_id(name):
    return uuid5(NAMESPACE_URL, f"openqms/e2e/{PREFIX}/{name}")


def report_content(audit_summary, package, outputs, minutes):
    sections = []
    for key, title, note in (
        ("quality_goals", "质量目标实现程度", "QG-2026-014 来料首次合格 48/50 = 96%，低于 98% 目标。"),
        ("internal_audits", "审核结果", audit_summary),
        ("customer_performance", "顾客绩效", "5 件不合格 / 1,000 件发运 = 5,000 PPM。"),
    ):
        evidence = package.get(key)
        sections.append({
            "key": key, "title": title, "source": "data_package", "base_text": note,
            "ai_analysis": "", "findings": [], "recommendations": [], "manual_text": "", "data_snapshot": evidence,
        })
    snapshot = package["snapshot_id"]
    sources = {"snapshot_id": snapshot, "source_ids": ["AUD-2026-011", "QG-2026-014"]}
    decisions = []
    for category, reason in (("improvement_opportunity", "独立核对 L1120 复检与整改"),
                             ("system_change", "保留首件与夜班检查的现行控制"),
                             ("resource_need", "落实评审所需测量资源")):
        decision = {"category": category, "reason": reason, **sources}
        action = next((output for output in outputs if output.category == category), None)
        decision["action_required"] = action is not None
        if action:
            decision.update(responsible_id=str(action.responsible_id), due_date=action.due_date.isoformat(),
                            verification_method=action.workflow_data["verification_method"])
        decisions.append(decision)
    return {"generated_at": SIGN_TIME.isoformat(), "generation_model": None, "snapshot_id": snapshot,
            "llm_enriched": False, "sections": sections,
            "executive_summary": "PV-42 管理评审结论：维持体系适宜性，继续验证 L1120 整改。",
            "overall_recommendations": [], "meeting_minutes": minutes,
            "conclusions": [
                {"topic": "suitability", "finding": "维持质量管理体系，继续核对夜班覆盖", **sources},
                {"topic": "adequacy", "finding": "充分性依托现有体系并补齐资源", **sources},
                {"topic": "effectiveness", "finding": "48／50，来料首次判定低于 98% 目标", **sources},
            ], "decisions": decisions}


async def seed_input_sources(db, line, manager, engineer):
    await seed_inspections(db, line, engineer, manager)
    first_judgment = await db.scalar(select(IqcInspection).where(IqcInspection.inspection_no == "IQC-QG-E2E-L1120"))
    goals = {"factory_id": line.factory_id, "period": "月度", "unit": "%",
             "target_value": "≥98%", "owner_id": manager.user_id, "status": "active",
             "approved_by": manager.user_id, "approved_at": SIGN_TIME}
    parent = await db.merge(QualityGoal(goal_id=fixture_id("GOAL-ROOT"), doc_no="QG-MR-E2E-ROOT",
                                        name="工厂来料目标", level=1, **goals))
    await db.flush()
    goal = await db.merge(QualityGoal(goal_id=fixture_id("GOAL"), doc_no="QG-2026-014",
                                     name="泵阀线来料首次判定合格率", level=2, parent_id=parent.goal_id,
                                     product_line_code=line.code, actual_value="96%", **goals))
    scope = {"factory_id": line.factory_id, "product_line_code": line.code, "created_by": manager.user_id}
    program = await db.merge(AuditProgram(program_id=fixture_id("PROGRAM"), program_no="AP-MR-E2E-2026", program_year=2026,
                                          audit_type="process", scope="泵阀线夜班换模", criteria="IATF 16949", **scope))
    await db.flush()
    audit = await db.merge(AuditPlan(audit_id=fixture_id("AUDIT"), plan_no="AUD-2026-011", program_id=program.program_id,
                                    planned_date=date(2026, 11, 28), audit_scope="泵阀线夜班换模",
                                    audit_criteria="IATF 16949", status="in_progress", **scope))
    await db.flush()
    finding = await db.merge(AuditFinding(finding_id=fixture_id("FINDING"), audit_id=audit.audit_id,
                                          factory_id=line.factory_id, created_by=manager.user_id,
                                          finding_type="major_nc", description="IA-F01 夜班整改待验证", status="open"))
    await db.flush()
    return {
        "quality_goals": {"doc_no": goal.doc_no, "goal_id": str(goal.goal_id), "target_value": 98, "actual_value": 96,
                          "numerator": 48, "denominator": 50, "source_document": first_judgment.inspection_no,
                          "source_id": str(first_judgment.inspection_id), "unit": "%", "metric_basis": "首次正式判定"},
        "internal_audits": {"audit_number": audit.plan_no, "audit_id": str(audit.audit_id), "coverage": "夜班待补审",
                            "doc_no": audit.plan_no, "night": "待补审", "reason": "夜班待补审",
                            "open_major": "IA-F01", "finding_id": str(finding.finding_id),
                            "unit": "项", "state": "partial", "metric_basis": "审核覆盖及实际审核记录"},
    }


async def seed():
    if not settings.E2E_MODE or settings.TENANT_MODE != "single":
        raise RuntimeError("Use a dedicated single-tenant E2E database for the management review cases.")
    async with async_session() as db:
        line = await db.get(ProductLine, E2E_PRODUCT_LINE["code"])
        users = (await db.scalars(select(User).where(User.username.in_(("admin", "engineer", "viewer", "manager"))))).all()
        accounts = {user.username: user for user in users}
        if line is None or len(accounts) != 4:
            raise RuntimeError("Run app.seed_e2e before loading the management review cases.")
        manager, engineer, viewer = (accounts[role] for role in ("manager", "engineer", "viewer"))
        for user, level in ((manager, PermissionLevel.APPROVE), (engineer, PermissionLevel.VIEW), (viewer, PermissionLevel.VIEW)):
            grant = await db.scalar(select(RolePermission).where(
                (RolePermission.role_id == user.role_id) & (RolePermission.module == Module.MANAGEMENT_REVIEW),
            ))
            if grant is None:
                db.add(RolePermission(role_id=user.role_id, module=Module.MANAGEMENT_REVIEW, permission_level=level))
            else:
                grant.permission_level = level
        await db.merge(ProductLine(code=OTHER_LINE, factory_id=line.factory_id, name="管理评审同厂其他产品线", is_active=True))
        await db.flush()
        input_sources = await seed_input_sources(db, line, manager, engineer)

        for suffix, title, status, report_status, product_line in (
            ("CLOSED", "PV-42 季度评审已共享", "closed", "final", line.code),
            ("DRAFT", "PV-42 未发布评审草稿", "draft", "none", line.code),
            ("READY", "PV-42 材料已经汇总", "data_collected", "none", line.code),
            ("INCOMPLETE", "PV-42 关键材料待补", "in_review", "none", line.code),
            ("SIGN", "PV-42 评审待定稿", "in_review", "draft", line.code),
            ("OTHER", "其他产品线季度评审", "closed", "final", OTHER_LINE),
        ):
            review_id = fixture_id(suffix)
            package = None if status == "draft" else {
                "snapshot_id": f"{PREFIX}-{suffix}-INPUT-1",
                "period_start": "2026-10-01", "period_end": "2026-11-30", "as_of": "2026-11-30T23:59:00+08:00",
                "scope": {"factory_id": str(line.factory_id), "product_line_codes": [product_line]},
                **(input_sources if product_line == line.code else {}),
                "customer_performance": {"source_id": "CUSTOMER-PPM", "actual_value": 5000, "denominator": 1000,
                                         "numerator": 5, "target": 1000, "unit": "PPM",
                                         "metric_basis": "顾客计分卡已确认独立不合格数／发运件数"},
            }
            if suffix == "INCOMPLETE":
                package["customer_performance"] = {"ppm": None, "shipments": None, "status": "unavailable", "critical": True}
                package["ready_to_finalize"] = False
            minutes = INTERNAL_MINUTES if suffix in {"CLOSED", "OTHER"} else None
            if suffix == "INCOMPLETE":
                minutes = "与会人员已记录评审讨论。"
            if suffix == "SIGN":
                minutes = "评审确认体系适宜、充分、有效，按决定验证 L1120 整改。"
            review = await db.merge(ManagementReview(
                review_id=review_id, doc_no=f"{PREFIX}-{suffix}", title=title,
                review_date=MEETING_DATE, actual_date=MEETING_DATE if status in {"in_review", "closed"} else None,
                status=status, report_status=report_status, generated_report=None, product_line_code=product_line,
                factory_id=line.factory_id, chair_person_id=manager.user_id,
                location="E2E 工厂评审室", participants=[{"user_id": str(manager.user_id), "name": "周敏"}],
                meeting_minutes=minutes, data_package=package, created_by=manager.user_id,
                manual_inputs={"external_factors": "年度评审需跟踪 L1120 整改。"},
                attachments=[],
            ))
            await db.flush()
            if suffix == "SIGN":
                await db.execute(delete(ReviewReport).where(ReviewReport.review_id == review_id))
            outputs = []
            if suffix in {"CLOSED", "SIGN", "OTHER"}:
                for name, owner, category, action_state in (
                    (OPEN_ACTION, engineer, "improvement_opportunity", "in_progress"),
                    (OTHER_ACTION, manager, "resource_need", "pending"),
                ):
                    output = await db.merge(ReviewOutput(
                        output_id=fixture_id(f"{suffix}/{category}"), review_id=review_id,
                        factory_id=line.factory_id, category=category, description=name,
                        responsible_id=owner.user_id, due_date=DUE_DATE, status=action_state,
                        completion_notes=None, verified_by=None, verified_at=None, verification_notes=None,
                        workflow_data={"verification_method": "核对下一期首件原始记录" if owner == engineer else "核对测量工位运行记录"},
                    ))
                    outputs.append(output)
            await db.flush()
            if report_status != "none":
                review.generated_report = report_content("AUD-2026-011 夜班待补审，重大项 IA-F01 待验证。", package, outputs, minutes)
            if suffix == "CLOSED":
                latest_package = package | {
                    "snapshot_id": f"{PREFIX}-{suffix}-INPUT-2",
                    "internal_audits": package["internal_audits"] | {
                        "night": "已补充", "state": "available", "reason": None, "source_ref": "PV42-OP20-NIGHT-01",
                    },
                }
                latest = report_content("AUD-2026-011 夜班后续验证记录已补充，保留原始评审数据包。", latest_package, outputs, minutes)
                for version, archived_content, archived_package in (
                    (1, review.generated_report, package), (2, latest, latest_package),
                ):
                    await db.merge(ReviewReport(
                        report_id=fixture_id(f"{suffix}/V{version}"), review_id=review_id, version_no=version,
                        content=archived_content, created_by=manager.user_id,
                        finalized_by=manager.user_id, finalized_at=SIGN_TIME,
                        snapshot={
                            "review_number": review.doc_no, "data_package": archived_package, "scope": archived_package["scope"],
                            "meeting_minutes": minutes,
                            "outputs": [ReviewOutputResponse.model_validate(output).model_dump(mode="json") for output in outputs],
                        },
                    ))
                review.generated_report = latest
                review.data_package = latest_package
        await db.commit()


if __name__ == "__main__":
    asyncio.run(seed())
