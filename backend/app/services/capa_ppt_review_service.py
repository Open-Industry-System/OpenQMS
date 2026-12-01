"""PPT sub-agent review + correction loop (US-E2E-01.10).

Only returns (PptContent, ReviewResult) and does not render pptx -- the final rendering happens once in the API layer.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import agent_review_skill_service, capa_ppt_service, capa_service
from app.services.capa_ppt_service import PptContent, PptPage
from app.services.agent import provider_adapter


REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "passed": {"type": "boolean"},
        "issues": {"type": "array", "items": {"type": "string"}},
        "suggestions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["passed", "issues", "suggestions"],
}


# correction output: only the section values of each page (presentation layer); stored facts such as linked/verification stay untouched
CORRECTION_SCHEMA = {
    "type": "object",
    "properties": {
        "pages": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "sections": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "label": {"type": "string"},
                                "value": {"type": "string"},
                            },
                            "required": ["label", "value"],
                        },
                    },
                },
                "required": ["title", "sections"],
            },
        }
    },
    "required": ["pages"],
}


PPT_REVIEW_RUNTIME_CONTEXT = (
    "The version/status/rounds of the generation info are filled in by the rendering layer after the review; "
    "this review stage must not assess, question or correct them.\n"
    "When no FMEA, SCAR or risk alert is linked, 'none' in the appendix faithfully reflects the database and is valid; "
    "do not request or invent link facts."
)


@dataclass
class ReviewOutcome:
    passed: bool
    issues: list[str]
    suggestions: list[str]

    @property
    def report(self) -> dict:
        return {"issues": self.issues, "suggestions": self.suggestions}


@dataclass
class ReviewResult:
    status: str           # passed/skipped/needs_review
    rounds: int           # 0=not reviewed/skipped, 1-3 = review rounds
    report: dict | None   # {"issues":[...], "suggestions":[...]} or None (skipped)


async def review_and_correct(
    db: AsyncSession, capa_id: uuid.UUID, pc, tenant_schema: str, *, scope=None,
) -> tuple[PptContent, ReviewResult]:
    """Generate -> review -> correct loop, at most 3 rounds. pc=None means no LLM is configured. Returns (content, review)."""
    capa = await capa_service.get_capa(db, capa_id)
    if capa is None:
        raise ValueError("CAPA does not exist")
    from app.services.capa_d5_measures import require_legacy_d5_only
    if pc is not None:
        await require_legacy_d5_only(db, capa_id)
    content = await capa_ppt_service.generate_content(db, capa_id, scope=scope)

    # 1. built-in rule check (does not use LLM rounds)
    rule_issues = capa_ppt_service._validate_ppt_content(content, capa)
    if rule_issues:
        content = await _correct_by_issues(db, capa_id, rule_issues, scope=scope)
        # re-check after correction; if still present (missing data cannot be completed automatically, §101 no invented data), keep them to expose
        rule_issues = capa_ppt_service._validate_ppt_content(content, capa)

    # remaining rule issues = structure/data gaps that correction (re-reading data, §46) cannot fill -> needs_review and expose the report;
    # never silently skipped and no LLM rounds used (the LLM cannot fix missing data either; 3 rounds would be wasted).
    if rule_issues:
        return content, ReviewResult("needs_review", 0, {"issues": rule_issues, "suggestions": []})

    # 2. no rule issues: LLM not configured -> skip the sub-agent review
    if pc is None:
        return content, ReviewResult("skipped", 0, None)

    # 3. LLM review loop (at most 3 rounds)
    skill = await agent_review_skill_service.get_by_name(db, tenant_schema, "capa_ppt_review")
    if skill is None:
        # skill not configured/not seeded -- do not disguise it as "LLM call error", report the concrete configuration problem
        return content, ReviewResult("needs_review", 0, {
            "issues": ["Review skill not configured (capa_ppt_review); ask an administrator to configure it or check the seed"],
            "suggestions": [],
        })
    last_report: dict = {"issues": [], "suggestions": []}
    corrected = False  # whether LLM-corrected content was adopted (adopted -> never passed automatically, forces needs_review)
    for round_idx in range(1, 4):
        # review loop errors (timeout/auth/response format) are FAILED conditions of story §92; do not swallow them as needs_review here;
        # let the error propagate so the API layer returns 500. LLM not configured (ProviderNotConfigured) is already handled as skipped via pc=None in the API layer.
        review = await _subagent_review(pc, skill, content)
        last_report = review.report
        if review.passed:
            if corrected:
                # content was auto-corrected by the LLM (§101 "no invented data" cannot be guaranteed by structural checks)→
                # never mark passed automatically; force needs_review + flag that a human must confirm no data was invented.
                last_report = {
                    "issues": list(last_report.get("issues", [])) + ["Content was auto-corrected by the LLM; a human must confirm that no data was invented"],
                    "suggestions": last_report.get("suggestions", []),
                }
                return content, ReviewResult("needs_review", round_idx, last_report)
            return content, ReviewResult("passed", round_idx, last_report)
        if round_idx < 3:
            corrected_content = await _correct_by_suggestions(pc, skill, content, review.suggestions)
            # only adopt and mark corrected when the correction produced "new content that passes the rule check" (reverting to the original does not count)
            if corrected_content is not content and not capa_ppt_service._validate_ppt_content(corrected_content, capa):
                content = corrected_content
                corrected = True
            # else: correction reverted to the original (structure mismatch/LLM error) or broke the rules -> keep the original content, corrected unchanged
        else:
            return content, ReviewResult("needs_review", 3, last_report)


async def _subagent_review(pc, skill, content) -> ReviewOutcome:
    """Build the review prompt = skill.content + runtime context + serialized PptContent -> LLM -> parse."""
    prompt = (
        f"{skill.content}\n\n--- Review runtime context ---\n{PPT_REVIEW_RUNTIME_CONTEXT}"
        f"\n\n--- PPT content to review ---\n{_serialize_content(content)}"
    )
    result = await provider_adapter.complete_json(pc, prompt, REVIEW_SCHEMA)
    return ReviewOutcome(
        passed=result["passed"], issues=result["issues"], suggestions=result["suggestions"],
    )


async def _subagent_correct(pc, skill, content, suggestions) -> PptContent:
    """LLM The LLM rewrites the section values of each page according to the suggestions (presentation layer).

    Constraint (story §101 "no invented data"): only rephrase existing content, never add facts not present in the input
    facts; keep the 11-page structure and labels unchanged;linked_fmea_node/scars/alerts/verifications
    stored facts stay untouched. Structure mismatch (page count/titles differ) -> revert to the original (no damage); the next round reviews the original.
    """
    sug_text = "\n".join(f"- {s}" for s in suggestions) or "- (no concrete suggestion)"
    prompt = (
        f"{skill.content}\n\n--- Review runtime context ---\n{PPT_REVIEW_RUNTIME_CONTEXT}"
        f"\n\n--- PPT content to correct ---\n{_serialize_content(content)}"
        f"\n\n--- Review suggestions ---\n{sug_text}"
        "\n\nRevise the section values of each page accordingly to address the suggestions. Constraint: only rephrase existing content, "
        "never add facts that are not in the input (no invented data); keep the page count and every page's title/label unchanged. "
        "Output JSON: {pages: [{title, sections: [{label, value}]}]}"
    )
    result = await provider_adapter.complete_json(pc, prompt, CORRECTION_SCHEMA)
    return _apply_revised_pages(content, result.get("pages", []))


def _apply_revised_pages(content: PptContent, revised_pages: list) -> PptContent:
    """Apply the LLM-revised pages back to the PptContent.

    Strict structure protection (prevents the LLM from breaking the PPT structure): page count, page titles, section count per page,label
    sequence must match the original exactly; any mismatch -> revert to the original (never delete sections, change labels or add).
    Only the section values may be rewritten (presentation layer). Semantic checks (required non-empty etc.) are re-run by the caller via
    _validate_ppt_content as safety net.

    no-op detection: if every value equals the original (LLM returned it unchanged), return the original object so the caller's
    `corrected_content is not content` check does not count it as a correction and a no-op rewrite is not mistaken for corrected.
    """
    if not revised_pages or len(revised_pages) != len(content.pages):
        return content
    revised = []
    changed = False
    for orig, rev in zip(content.pages, revised_pages):
        if rev.get("title") != orig.title:
            return content
        rev_sections = rev.get("sections") or []
        orig_labels = [s["label"] for s in orig.sections]
        rev_labels = [s.get("label", "") for s in rev_sections]
        # section section count and label sequence must match (no deleting/adding/renaming labels)
        if len(rev_sections) != len(orig.sections) or rev_labels != orig_labels:
            return content
        new_sections = [
            {"label": s.get("label", ""), "value": s.get("value", "")} for s in rev_sections
        ]
        for orig_s, new_s in zip(orig.sections, new_sections):
            if orig_s.get("value") != new_s["value"]:
                changed = True
        revised.append(PptPage(title=orig.title, sections=new_sections))
    if not changed:
        return content  # LLM returned unchanged -> treated as not corrected, return the original object
    return PptContent(
        capa_id=content.capa_id, pages=revised,
        linked_fmea_node=content.linked_fmea_node, linked_scars=content.linked_scars,
        linked_risk_alerts=content.linked_risk_alerts,
        root_cause_verifications=content.root_cause_verifications,
    )


def _serialize_content(content) -> str:
    """PptContent Serialize to text readable by the LLM."""
    lines = []
    for p in content.pages:
        lines.append(f"## {p.title}")
        for s in p.sections:
            lines.append(f"- {s['label']}: {s['value']}")
    return "\n".join(lines)


async def _correct_by_issues(db, capa_id, issues, *, scope=None) -> PptContent:
    """Rebuild PptContent for rule issues: re-read the latest stored data (§46 "re-read data").

    Rule issues (page count/required non-empty/FMEA consistency) are structure or data gaps: the structure is fixed by generate_content
    (always 11 pages, so page count issues never trigger); "D page empty" is missing data and per §101 "no invented data"
    cannot be completed automatically -> if it remains, review_and_correct short-circuits to needs_review (no LLM rounds).
    """
    return await capa_ppt_service.generate_content(db, capa_id, scope=scope)


async def _correct_by_suggestions(pc, skill, content, suggestions) -> PptContent:
    """Rewrite each page's sections with the LLM according to the LLM suggestions (under the §101 "no invented data" constraint).

    Correction errors -> no 500: the review already produced a report and only the auto-correction failed -> revert to the original; the next round reviews
    the original; still failing after 3 rounds -> needs_review + report (review output kept, issues/suggestions visible to the user).
    """
    try:
        return await _subagent_correct(pc, skill, content, suggestions)
    except Exception:
        return content
