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
from app.services.agent import audit as audit_mod, provider_adapter

if TYPE_CHECKING:
    from app.models.user import User

logger = logging.getLogger(__name__)

REPORT_SECTIONS = [
    {"key": "previous_review_actions", "title": "1. Status of actions from previous management reviews", "source": "data_package"},
    {"key": "quality_goals", "title": "2. Achievement of quality objectives", "source": "data_package"},
    {"key": "internal_audits", "title": "3. Audit results", "source": "data_package"},
    {"key": "capa_stats", "title": "4. Nonconformities and corrective actions", "source": "data_package"},
    {"key": "fmea_risks", "title": "5. FMEA risk analysis", "source": "data_package"},
    {"key": "spc_capability", "title": "6. SPC process capability", "source": "data_package"},
    {"key": "supplier_performance", "title": "7. External provider performance", "source": "data_package"},
    {"key": "external_factors", "title": "8. Changes in internal and external issues", "source": "manual_input"},
    {"key": "resource_adequacy", "title": "9. Adequacy of resources", "source": "manual_input"},
    {"key": "customer_satisfaction", "title": "10. Customer satisfaction and feedback", "source": "manual_input"},
    {"key": "equipment_monitoring", "title": "11. Monitoring and measurement results (equipment)", "source": "manual_input"},
    {"key": "copq", "title": "12. Cost of poor quality", "source": "manual_input"},
    {"key": "manufacturing_feasibility", "title": "13. Manufacturing feasibility assessment", "source": "manual_input"},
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
        return "No data yet."
    lines = []
    for k, v in data.items():
        if isinstance(v, dict):
            lines.append(f"- {k}: {json.dumps(v, ensure_ascii=False)}")
        else:
            lines.append(f"- {k}: {v}")
    return "\n".join(lines) or "No data yet."


def _format_manual_input_section(key: str, data: dict | str | None) -> str:
    if data is None:
        return "Not entered."
    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        return data.get("summary", "Not entered.")
    return "Not entered."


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
    return f"""You are a senior quality management system auditor writing a report section for an ISO 9001 §9.3 management review.

[Review information]
Review number: {review.doc_no}
Review topic: {review.title}
Product line: {review.product_line_code or "whole plant"}

[Section] {section['title']}

[Base content]
{section['base_text'][:1500]}

Based on the content above, generate the analysis, key findings and improvement recommendations for this section.
The output must be strict JSON without any Markdown code blocks or other explanations."""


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
    return f"""Based on the following management review section summaries, generate an executive summary and a list of overall improvement recommendations.

[Review number] {review.doc_no}
[Review topic] {review.title}

[Section summaries]
{combined[:3000]}

Output JSON containing executive_summary (string) and overall_recommendations (string array)."""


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
        return "[Note] Data has not been aggregated yet; the report is based on the existing manual input. Regenerate after 'Aggregate data' for a complete report."
    return "(AI service not configured or AI generation failed; fell back to rule-generated section content.)"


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
    await db.refresh(review, ["generated_report"])
    if review.report_status == "final":
        raise ValueError("report is finalized, reopen before editing")
    if review.status == "closed":
        raise ValueError("cannot edit report of a closed review")

    content = {**content, "updated_at": datetime.now(UTC).isoformat()}
    review.generated_report = content
    review.report_status = "draft"
    await _write_audit(db, review.review_id, user.user_id, "REPORT_SAVE_DRAFT", {
        "sections_count": len(content.get("sections", [])),
    })
    await db.commit()
    return content


async def finalize_report(
    db: AsyncSession,
    review: ManagementReview,
    user: "User",
) -> ReviewReport:
    # Lock review row first, then re-read state under lock to prevent stale checks
    await db.execute(
        select(ManagementReview)
        .where(ManagementReview.review_id == review.review_id)
        .with_for_update()
    )
    await db.refresh(review, ["generated_report"])
    if review.report_status != "draft":
        raise ValueError("only draft report can be finalized")
    if review.status == "closed":
        raise ValueError("cannot finalize report of a closed review")
    if not review.generated_report:
        raise ValueError("no report content to finalize")

    result = await db.execute(
        select(func.coalesce(func.max(ReviewReport.version_no), 0))
        .where(ReviewReport.review_id == review.review_id)
    )
    next_version = (result.scalar() or 0) + 1

    snapshot = ReviewReport(
        review_id=review.review_id,
        version_no=next_version,
        content=review.generated_report,
        created_by=user.user_id,
        finalized_by=user.user_id,
        finalized_at=datetime.now(UTC),
    )
    db.add(snapshot)
    review.report_status = "final"
    await _write_audit(db, review.review_id, user.user_id, "REPORT_FINALIZE", {
        "version_no": next_version,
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
) -> ManagementReview:
    if review.report_status != "final":
        raise ValueError("only finalized report can be reopened")
    if review.status == "closed":
        raise ValueError("cannot reopen report of a closed review")
    review.report_status = "draft"
    await _write_audit(db, review.review_id, user.user_id, "REPORT_REOPEN", {})
    await db.commit()
    await db.refresh(review)
    return review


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
    lines.append("# Management review report")
    lines.append("")
    lines.append(f"Generated at: {content.get('generated_at', '')}")
    lines.append(f"Generation model: {content.get('generation_model', '')}")
    lines.append("")

    summary = content.get("executive_summary", "")
    if summary:
        lines.append("## Executive summary")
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
                lines.append("**Analysis:**")
                lines.append(section["ai_analysis"])
            if section.get("findings"):
                lines.append("")
                lines.append("**Key findings:**")
                for finding in section["findings"]:
                    lines.append(f"- {finding}")
            if section.get("recommendations"):
                lines.append("")
                lines.append("**Improvement recommendations:**")
                for rec in section["recommendations"]:
                    lines.append(f"- {rec}")
        lines.append("")

    overall = content.get("overall_recommendations", [])
    if overall:
        lines.append("## Overall improvement recommendations")
        for rec in overall:
            lines.append(f"- {rec}")
        lines.append("")

    return "\n".join(lines)
