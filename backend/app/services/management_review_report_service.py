import asyncio
import hashlib
import json
import logging
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.audit import AuditLog
from app.models.management_review import ManagementReview
from app.models.management_review_report import ReviewReport
from app.schemas.management_review import ReviewOutputResponse
from app.services import management_review_input_service as inputs
from app.services import management_review_service as reviews
from app.services import management_review_workflow as workflow
from app.services.agent import audit as audit_mod, provider_adapter

if TYPE_CHECKING:
    from app.models.user import User

logger = logging.getLogger(__name__)

REPORT_SECTIONS = [
    {"key": "previous_review_actions", "title": "1. 以往管理评审措施落实情况", "source": "data_package"},
    {"key": "quality_goals", "title": "2. 质量目标实现程度", "source": "data_package"},
    {"key": "internal_audits", "title": "3. 审核结果", "source": "data_package"},
    {"key": "capa_stats", "title": "4. 不合格与纠正措施", "source": "data_package"},
    {"key": "fmea_risks", "title": "5. FMEA 风险分析", "source": "data_package"},
    {"key": "spc_capability", "title": "6. SPC 过程能力", "source": "data_package"},
    {"key": "supplier_performance", "title": "7. 外部供方绩效", "source": "data_package"},
    {"key": "external_factors", "title": "8. 内外部因素变化", "source": "manual_input"},
    {"key": "resource_adequacy", "title": "9. 资源充分性", "source": "manual_input"},
    {"key": "customer_satisfaction", "title": "10. 顾客满意与反馈", "source": "manual_input"},
    {"key": "equipment_monitoring", "title": "11. 监视测量结果（设备）", "source": "manual_input"},
    {"key": "copq", "title": "12. 不良质量成本", "source": "manual_input"},
    {"key": "manufacturing_feasibility", "title": "13. 制造可行性评估", "source": "manual_input"},
]

LLM_SECTION_SCHEMA = {
    "type": "object",
    "properties": {
        "analysis": {"type": "string"},
        "findings": {"type": "array", "items": {"type": "string"}},
        "recommendations": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["analysis", "findings", "recommendations"],
}

LLM_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "sections": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "analysis": {"type": "string"},
                    "findings": {"type": "array", "items": {"type": "string"}},
                    "recommendations": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["key", "analysis", "findings", "recommendations"],
            },
        },
        "executive_summary": {"type": "string"},
        "overall_recommendations": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["sections", "executive_summary", "overall_recommendations"],
}


def _format_data_package_section(key: str, data: dict | None) -> str:
    if not data:
        return "暂无数据。"
    lines = []
    for k, v in data.items():
        if isinstance(v, dict):
            lines.append(f"- {k}: {json.dumps(v, ensure_ascii=False)}")
        else:
            lines.append(f"- {k}: {v}")
    return "\n".join(lines) or "暂无数据。"


def _format_manual_input_section(key: str, data: dict | str | None) -> str:
    if data is None:
        return "未录入。"
    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        return data.get("summary", "未录入。")
    return "未录入。"


def _build_sections(data_package: dict | None, manual_inputs: dict | None) -> list[dict]:
    data_package = data_package or {}
    manual_inputs = manual_inputs or {}
    sections = []
    for meta in REPORT_SECTIONS:
        key = meta["key"]
        if meta["source"] == "data_package":
            snapshot = data_package.get(key)
            base_text = _format_data_package_section(key, snapshot)
        else:
            snapshot = manual_inputs.get(key)
            base_text = _format_manual_input_section(key, snapshot)
        sections.append({
            "key": key,
            "title": meta["title"],
            "source": meta["source"],
            "base_text": base_text,
            "ai_analysis": "",
            "findings": [],
            "recommendations": [],
            "manual_text": "",
            "data_snapshot": snapshot,
        })
    return sections


def _build_section_prompt(section: dict, review: ManagementReview) -> str:
    return f"""你是一位资深的质量管理体系审核员，正在为 ISO 9001 §9.3 管理评审撰写报告章节。

【评审信息】
评审编号：{review.doc_no}
评审主题：{review.title}
产品线：{review.product_line_code or "全厂"}

【章节】{section['title']}

【基础内容】
{section['base_text'][:1500]}

请基于以上内容，生成该章节的分析、关键发现和改进建议。
输出必须严格为 JSON，不要包含任何 Markdown 代码块或其他说明。"""


async def _enrich_with_llm(
    sections: list[dict],
    review: ManagementReview,
    pc,
    report_llm_timeout: int | None = None,
) -> tuple[list[dict], int, list[str]]:
    if pc is None:
        return sections, 0, []

    timeout = report_llm_timeout or settings.REPORT_LLM_TIMEOUT
    section_attempted = 0
    section_failed_keys: list[str] = []
    for section in sections:
        section_attempted += 1
        try:
            prompt = _build_section_prompt(section, review)
            response = await asyncio.wait_for(
                provider_adapter.complete_json(pc, prompt, LLM_SECTION_SCHEMA),
                timeout=timeout,
            )
            section["ai_analysis"] = str(response.get("analysis", "")).strip()
            section["findings"] = [str(x) for x in response.get("findings", []) if x]
            section["recommendations"] = [str(x) for x in response.get("recommendations", []) if x]
        except Exception as e:
            logger.warning("LLM enrichment failed for section %s: %s", section["key"], e)
            section_failed_keys.append(section["key"])
    return sections, section_attempted, section_failed_keys


def _build_executive_prompt(sections: list[dict], review: ManagementReview) -> str:
    summary_lines = []
    for s in sections:
        summary_lines.append(f"{s['title']}: {s['base_text'][:200]}")
    combined = "\n".join(summary_lines)
    return f"""基于以下管理评审各章节摘要，生成一份执行摘要（executive summary）和整体改进建议列表。

【评审编号】{review.doc_no}
【评审主题】{review.title}

【章节摘要】
{combined[:3000]}

请输出 JSON，包含 executive_summary（字符串）和 overall_recommendations（字符串数组）。"""


async def _generate_executive_summary(
    sections: list[dict],
    review: ManagementReview,
    pc,
    report_llm_timeout: int | None = None,
) -> tuple[str, list[str], bool]:
    if pc is None:
        return _fallback_executive_summary(review), [], False
    timeout = report_llm_timeout or settings.REPORT_LLM_TIMEOUT
    try:
        response = await asyncio.wait_for(
            provider_adapter.complete_json(
                pc,
                _build_executive_prompt(sections, review),
                {
                    "type": "object",
                    "properties": {
                        "executive_summary": {"type": "string"},
                        "overall_recommendations": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["executive_summary", "overall_recommendations"],
                },
            ),
            timeout=timeout,
        )
        return (
            str(response.get("executive_summary", "")).strip(),
            [str(x) for x in response.get("overall_recommendations", []) if x],
            False,
        )
    except Exception as e:
        logger.warning("LLM executive summary failed: %s", e)
        return _fallback_executive_summary(review), [], True


def _fallback_executive_summary(review: ManagementReview) -> str:
    if not review.data_package:
        return "【提示】当前尚未汇总数据，报告内容基于现有手工输入生成。建议在「汇总数据」后重新生成以获得完整报告。"
    return "（未配置 AI 服务或 AI 生成失败，已回退到规则生成的章节内容。）"


async def generate_report(
    db: AsyncSession,
    review: ManagementReview,
    user: "User",
    *,
    use_llm: bool = True,
    report_llm_timeout: int | None = None,
    tenant_schema: str = "public",
) -> dict:
    if review.status == "closed":
        raise ValueError("cannot generate report for closed review")
    if review.report_status == "final":
        raise ValueError("report is finalized, reopen before regenerating")

    # Explicitly load deferred JSONB columns to avoid MissingGreenlet in async mode
    await db.refresh(review, ["data_package", "manual_inputs", "generated_report"])
    initial_snapshot = (review.data_package or {}).get("snapshot_id")
    sections = _build_sections(review.data_package, review.manual_inputs)

    try:
        pc = await provider_adapter.build_client(db)
    except provider_adapter.ProviderNotConfiguredError:
        pc = None

    section_failed_keys: list[str] = []
    summary_failed = False
    section_attempted = 0

    if use_llm and pc is not None:
        sections, section_attempted, section_failed_keys = await _enrich_with_llm(
            sections, review, pc, report_llm_timeout=report_llm_timeout
        )

    if use_llm and pc is not None:
        executive_summary, overall_recommendations, summary_failed = await _generate_executive_summary(
            sections, review, pc, report_llm_timeout=report_llm_timeout
        )
    else:
        executive_summary = _fallback_executive_summary(review)
        overall_recommendations = []

    model_name = (pc.model if pc else None) or settings.LLM_MODEL or "rule-only"

    # Recompute llm_enriched (old _enrich_with_llm returned this bool) for content
    # assembly + CRUD audit changed_fields that previously read it. Semantic:
    # "at least one section was LLM-enriched" = attempted > 0 and not all failed.
    llm_enriched = section_attempted > 0 and section_attempted > len(section_failed_keys)

    content = {
        "generated_at": datetime.now(UTC).isoformat(),
        "generation_model": model_name,
        "llm_enriched": llm_enriched,
        "sections": sections,
        "executive_summary": executive_summary,
        "overall_recommendations": overall_recommendations,
    }

    await reviews.lock_review(db, review)
    if review.report_status == "final" or review.status == "closed" or (
        (review.data_package or {}).get("snapshot_id") != initial_snapshot
    ):
        raise ValueError("评审材料已变化，请重新生成草稿")
    content = await bind_draft(db, review, content)
    review.generated_report = content
    review.report_status = "draft"

    # --- LLM audit (only when LLM was attempted) ---
    if use_llm and pc is not None:
        if not section_failed_keys and not summary_failed:
            audit_status = "success"
        else:
            audit_status = "llm_failed"
        sections_hash = hashlib.sha256(
            json.dumps([s["key"] for s in sections], sort_keys=True, default=str).encode()
        ).hexdigest()[:16]
        await audit_mod.write_audit_raw(
            db,
            user_id=user.user_id,
            factory_id=review.factory_id,
            tenant_schema=tenant_schema,
            table_name="management_reviews",
            record_id=review.review_id,
            action="llm_report_generate",
            correlation_id=uuid.uuid5(
                uuid.NAMESPACE_URL, f"mgmt_review:{review.review_id}:{sections_hash}"
            ),
            new_values={
                "status": audit_status,
                "model": model_name,
                "section_attempted": section_attempted,
                "section_failed_keys": section_failed_keys,
                "summary_failed": summary_failed,
            },
        )

    await _write_audit(db, review.review_id, user.user_id, "REPORT_GENERATE", {
        "model": model_name, "llm_enriched": llm_enriched,
    })
    await db.commit()
    return content


async def save_report_draft(
    db: AsyncSession,
    review: ManagementReview,
    content: dict,
    user: "User",
) -> dict:
    await reviews.lock_review(db, review)
    if review.report_status == "final":
        raise ValueError("report is finalized, reopen before editing")
    if review.status == "closed":
        raise ValueError("cannot edit report of a closed review")

    content = await bind_draft(db, review, content)
    content["updated_at"] = datetime.now(UTC).isoformat()
    review.generated_report = content
    review.report_status = "draft"
    await _write_audit(db, review.review_id, user.user_id, "REPORT_SAVE_DRAFT", {
        "sections_count": len(content.get("sections", [])),
    })
    await db.commit()
    return content


async def bind_draft(db, review, content):
    package = review.data_package or {}
    snapshot_id = package.get("snapshot_id")
    if snapshot_id and content.get("snapshot_id") not in {None, snapshot_id}:
        raise ValueError("评审草稿引用了失效材料版本")
    previous = dict(review.workflow_data or {})
    signed = await db.scalar(select(func.max(ReviewReport.version_no)).where(ReviewReport.review_id == review.review_id)) or 0
    draft_version = max(previous.get("draft_version", 0), signed) + 1
    review.workflow_data = previous | {"draft_version": draft_version, "draft_snapshot_id": snapshot_id}
    return content | {"draft_version": draft_version, "snapshot_id": snapshot_id}


async def finalize_report(
    db: AsyncSession,
    review: ManagementReview,
    user: "User",
    *,
    signoff=None,
    enforce: bool = False,
) -> ReviewReport:
    await reviews.lock_review(db, review)
    if enforce and review.chair_person_id != user.user_id:
        raise PermissionError("仅指定主持人可签发评审报告")
    if review.report_status != "draft":
        raise ValueError("only draft report can be finalized")
    if review.status == "closed":
        raise ValueError("cannot finalize report of a closed review")
    if not review.generated_report:
        raise ValueError("no report content to finalize")

    next_version = (await db.scalar(select(func.max(ReviewReport.version_no)).where(
        ReviewReport.review_id == review.review_id,
    )) or 0) + 1
    package = review.data_package or {}
    state = review.workflow_data or {}
    content = review.generated_report
    scope = await inputs.actual_scope(db, review) if enforce else []
    if enforce:
        if review.status != "in_review" or not (review.meeting_minutes or content.get("meeting_minutes") or "").strip():
            raise ValueError("签发前须开展会议并人工确认会议纪要")
        current_snapshot = package.get("snapshot_id")
        current_draft = state.get("draft_version") or content.get("draft_version") or next_version
        if (not signoff or not current_snapshot or signoff.snapshot_id != current_snapshot
                or signoff.draft_version != current_draft
                or state.get("draft_snapshot_id", current_snapshot) != current_snapshot):
            raise ValueError("评审签发所选材料或草稿版本已变化")
        workflow.check_critical_inputs(package, state)
        workflow.validate_claims(content, package, current_snapshot, scope)
        workflow.validate_decisions(content, package, review.chair_person_id, scope)
        for decision in content.get("decisions") or []:
            if decision.get("action_required"):
                await inputs.check_person(db, review.factory_id, scope, uuid.UUID(decision["responsible_id"]))
    outputs = await reviews.list_outputs(db, review.review_id)
    evidence = {
        "scope": {"factory_id": str(review.factory_id), "product_line_codes": scope},
        "data_package": package, "meeting_minutes": review.meeting_minutes,
        "status": review.status, "review_title": review.title, "review_number": review.doc_no,
        "outputs": [ReviewOutputResponse.model_validate(output).model_dump(mode="json") for output in outputs],
    }

    snapshot = ReviewReport(
        review_id=review.review_id,
        version_no=next_version,
        content=content,
        snapshot=evidence,
        created_by=user.user_id,
        finalized_by=user.user_id,
        finalized_at=datetime.now(UTC),
    )
    db.add(snapshot)
    review.report_status = "final"
    await _write_audit(db, review.review_id, user.user_id, "REPORT_FINALIZE", {
        "version_no": next_version,
        "snapshot_id": package.get("snapshot_id"), "draft_version": state.get("draft_version"),
    })
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ValueError("version conflict detected, please retry")
    await db.refresh(snapshot)
    return snapshot


async def reopen_report_to_draft(
    db: AsyncSession,
    review: ManagementReview,
    user: "User",
    *,
    reason: str | None = None,
    base_version: int | None = None,
    affected_scope: list[str] | None = None,
) -> ManagementReview:
    await reviews.lock_review(db, review)
    if review.report_status != "final":
        raise ValueError("only finalized report can be reopened")
    if review.status == "closed":
        raise ValueError("cannot reopen report of a closed review")
    if review.chair_person_id != user.user_id:
        raise PermissionError("仅指定主持人可发起报告修订")
    latest = await db.scalar(select(func.max(ReviewReport.version_no)).where(ReviewReport.review_id == review.review_id))
    if not (reason or "").strip() or (base_version is not None and base_version != latest):
        raise ValueError("修订报告须记录原因并引用当前正式版本")
    if affected_scope and not set(affected_scope).issubset(await inputs.actual_scope(db, review)):
        raise ValueError("修订范围必须属于本评审厂线")
    review.report_status = "draft"
    await _write_audit(db, review.review_id, user.user_id, "REPORT_REOPEN", {
        "reason": reason, "base_version": latest, "affected_scope": affected_scope,
    })
    await db.commit()
    return await reviews.get_review(db, review.review_id)


async def list_report_versions(
    db: AsyncSession,
    review_id: uuid.UUID,
) -> list[ReviewReport]:
    result = await db.execute(
        select(ReviewReport)
        .where(ReviewReport.review_id == review_id)
        .order_by(ReviewReport.version_no.desc())
    )
    return list(result.scalars().all())


async def get_report_version(
    db: AsyncSession,
    report_id: uuid.UUID,
) -> ReviewReport | None:
    return await db.get(ReviewReport, report_id)


async def get_signed_report(db, review_id, version_no=None):
    query = select(ReviewReport).where(
        ReviewReport.review_id == review_id, ReviewReport.finalized_at.is_not(None), ReviewReport.finalized_by.is_not(None),
    )
    if version_no is not None:
        query = query.where(ReviewReport.version_no == version_no)
    return await db.scalar(query.order_by(ReviewReport.version_no.desc()).limit(1))


async def _write_audit(
    db: AsyncSession,
    review_id: uuid.UUID,
    user_id: uuid.UUID,
    action: str,
    changed_fields: dict,
) -> None:
    db.add(AuditLog(
        table_name="management_reviews",
        record_id=review_id,
        action=action,
        changed_fields=changed_fields,
        operated_by=user_id,
    ))


def export_report_markdown(content: dict) -> str:
    lines = []
    lines.append("# 管理评审报告")
    lines.append("")
    lines.append(f"生成时间：{content.get('generated_at', '')}")
    lines.append(f"生成模型：{content.get('generation_model', '')}")
    lines.append("")

    summary = content.get("executive_summary", "")
    if summary:
        lines.append("## 执行摘要")
        lines.append(summary)
        lines.append("")

    for section in content.get("sections", []):
        lines.append(f"## {section['title']}")
        if section.get("manual_text"):
            lines.append(section["manual_text"])
        else:
            lines.append(section.get("base_text", ""))
            if section.get("ai_analysis"):
                lines.append("")
                lines.append("**分析：**")
                lines.append(section["ai_analysis"])
            if section.get("findings"):
                lines.append("")
                lines.append("**关键发现：**")
                for finding in section["findings"]:
                    lines.append(f"- {finding}")
            if section.get("recommendations"):
                lines.append("")
                lines.append("**改进建议：**")
                for rec in section["recommendations"]:
                    lines.append(f"- {rec}")
        lines.append("")

    overall = content.get("overall_recommendations", [])
    if overall:
        lines.append("## 总体改进建议")
        for rec in overall:
            lines.append(f"- {rec}")
        lines.append("")

    return "\n".join(lines)
