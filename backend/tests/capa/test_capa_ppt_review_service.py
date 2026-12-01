import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import seed_e2e
from app.models.capa import CAPAEightD, CapaD7NodeAction, CapaRootCauseVerification
from app.services import agent_review_skill_service, capa_ppt_review_service, capa_ppt_service
from app.services.agent import provider_adapter
from app.services.capa_ppt_service import PptContent, PptPage

pytestmark = pytest.mark.requires_db


async def _make_capa(db, factory_id, user_id):
    capa = CAPAEightD(
        report_id=uuid.uuid4(), document_no="8D-REV-001", title="t",
        product_line_code="DC-DC-100", factory_id=factory_id, created_by=user_id,
        status="D8_CLOSURE",
        d1_team=[{"name": "J. Smith", "role": "Owner"}],
        d2_description="d2", d3_interim="d3", d4_root_cause="d4", d5_correction="d5",
        d6_verification="d6", d7_prevention="d7", d8_closure="d8",
    )
    db.add(capa)
    await db.flush()
    return capa


class _PC:
    pass  # fake provider client


async def test_subagent_prompts_exclude_post_review_metadata_and_preserve_absent_links(monkeypatch):
    """Neither the review nor the correction prompt may treat rendered fields or the DB-faithful "none" as something to fix."""
    prompts = []

    async def _mock(pc, prompt, response_schema):
        prompts.append(prompt)
        if response_schema is capa_ppt_review_service.REVIEW_SCHEMA:
            return {"passed": True, "issues": [], "suggestions": []}
        return {"pages": []}

    monkeypatch.setattr(provider_adapter, "complete_json", _mock)
    content = _base_content()
    skill = SimpleNamespace(content="Test review rules")
    await capa_ppt_review_service._subagent_review(_PC(), skill, content)
    await capa_ppt_review_service._subagent_correct(_PC(), skill, content, [])

    assert len(prompts) == 2
    for prompt in prompts:
        assert "The version/status/rounds of the generation info are filled in by the rendering layer after the review; this review stage must not assess, question or correct them." in prompt
        assert "When no FMEA, SCAR or risk alert is linked, 'none' in the appendix faithfully reflects the database and is valid; do not request or invent link facts." in prompt


async def test_knowledge_sink_seed_has_one_passed_d4_and_confirmed_d7(db, admin_user, default_factory):
    """The knowledge capture CAPA re-seed keeps only the fixed D4 passing evidence and D7 confirmed action."""
    admin_user.username = "admin"
    await db.flush()
    factory_ids = {seed_e2e.E2E_FACTORY_DC100["code"]: default_factory.id}
    await seed_e2e._seed_knowledge_sink(db, factory_ids)
    await seed_e2e._seed_knowledge_sink(db, factory_ids)

    capa = await db.scalar(select(CAPAEightD).where(
        CAPAEightD.document_no == seed_e2e.KNOWLEDGE_SINK_E2E_CAPA_DOC_NO
    ))
    verifications = list((await db.execute(select(CapaRootCauseVerification).where(
        CapaRootCauseVerification.capa_id == capa.report_id
    ))).scalars())
    actions = list((await db.execute(select(CapaD7NodeAction).where(
        CapaD7NodeAction.capa_id == capa.report_id
    ))).scalars())

    assert len(verifications) == 1
    verification = verifications[0]
    assert verification.verification_id == seed_e2e.KNOWLEDGE_SINK_VERIFICATION_ID
    assert verification.root_cause_text == capa.d4_root_cause
    assert verification.method == "reproduction"
    assert verification.result == "Bohrungsdurchmesser nach reproduziertem Verschleiß des Positionierstifts außer Toleranz"
    assert verification.is_verified is True
    assert verification.conclusion == "passed"
    assert verification.evidence_attachments == [{
        "filename": "D4-Versuchsprotokoll Verschleiß Positionierstift.pdf",
        "content_type": "application/pdf",
    }]

    assert len(actions) == 1
    action = actions[0]
    assert action.action_id == seed_e2e.KNOWLEDGE_SINK_D7_ACTION_ID
    assert action.action == "confirmed"
    assert action.fmea_id is None
    assert action.failure_mode_node_id == "rule:Verschleiß des Positionierstifts führt zu Bohrungsdurchmesser außer Toleranz"
    assert action.match_source == "rule"


async def test_skipped_when_clean_and_llm_off(db, admin_user, default_factory):
    """Complete CAPA + pc=None -> skipped, report=None (no rule issues, no LLM)."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    content, review = await capa_ppt_review_service.review_and_correct(
        db, capa.report_id, None, "public",
    )
    assert review.status == "skipped"
    assert review.rounds == 0
    assert review.report is None


async def test_rule_issues_return_needs_review(db, admin_user, default_factory):
    """Remaining rule issues (D1 empty, correction cannot fill it) -> needs_review + exposed report (not silently skipped, §92 incomplete content)."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    capa.d1_team = []  # D1 empty -> rule issue that correction (re-reading data) cannot fill
    await db.flush()
    content, review = await capa_ppt_review_service.review_and_correct(
        db, capa.report_id, None, "public",
    )
    assert review.status == "needs_review"
    assert review.rounds == 0
    assert review.report is not None
    assert any("D1" in i for i in review.report["issues"])


async def test_pass_first_round(db, admin_user, default_factory, monkeypatch):
    """LLM passes in the first round -> passed, rounds=1."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)

    async def _ok(pc, prompt, response_schema):
        return {"passed": True, "issues": [], "suggestions": []}

    monkeypatch.setattr(provider_adapter, "complete_json", _ok)
    content, review = await capa_ppt_review_service.review_and_correct(
        db, capa.report_id, _PC(), "public",
    )
    assert review.status == "passed"
    assert review.rounds == 1


async def test_pass_after_correction(db, admin_user, default_factory, monkeypatch):
    """First round fails + LLM correction + second round passes -> passed, rounds=2."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    review_calls = {"n": 0}

    async def _mock(pc, prompt, response_schema):
        if "passed" in response_schema.get("properties", {}):  # review call
            review_calls["n"] += 1
            return {"passed": review_calls["n"] >= 2, "issues": ["issue1"], "suggestions": ["fix1"]}
        # correction call -> returns empty pages -> revert to the original (structure intact)
        return {"pages": []}

    monkeypatch.setattr(provider_adapter, "complete_json", _mock)
    content, review = await capa_ppt_review_service.review_and_correct(
        db, capa.report_id, _PC(), "public",
    )
    assert review.status == "passed"
    assert review.rounds == 2


async def test_needs_review_after_3_rounds(db, admin_user, default_factory, monkeypatch):
    """3 all 3 rounds fail -> needs_review, rounds=3, last review report returned."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)

    async def _mock(pc, prompt, response_schema):
        if "passed" in response_schema.get("properties", {}):  # review call
            return {"passed": False, "issues": ["i"], "suggestions": ["s"]}
        return {"pages": []}  # correction reverts to the original

    monkeypatch.setattr(provider_adapter, "complete_json", _mock)
    content, review = await capa_ppt_review_service.review_and_correct(
        db, capa.report_id, _PC(), "public",
    )
    assert review.status == "needs_review"
    assert review.rounds == 3
    assert review.report == {"issues": ["i"], "suggestions": ["s"]}


def _base_content():
    return PptContent(
        capa_id=uuid.uuid4(),
        pages=[PptPage("A", [{"label": "x", "value": "1"}]), PptPage("B", [{"label": "y", "value": "2"}])],
        linked_fmea_node=None, linked_scars=[], linked_risk_alerts=[], root_cause_verifications=[],
    )


def test_apply_revised_pages_applies_values_preserves_linked():
    """LLM revision valid -> page values rewritten, stored facts (linked_*) kept."""
    base = _base_content()
    revised = [
        {"title": "A", "sections": [{"label": "x", "value": "1R"}]},
        {"title": "B", "sections": [{"label": "y", "value": "2"}]},
    ]
    out = capa_ppt_review_service._apply_revised_pages(base, revised)
    assert out.pages[0].sections[0]["value"] == "1R"   # rewritten
    assert out.pages[1].sections[0]["value"] == "2"     # untouched
    assert out.linked_fmea_node is None and out.linked_scars == []  # stored facts kept
    assert out.capa_id == base.capa_id


def test_apply_revised_pages_noop_returns_original():
    """All values unchanged (LLM returned it as is) -> original object returned, not counted as a correction (avoids false-positive needs_review)."""
    base = _base_content()
    revised = [
        {"title": "A", "sections": [{"label": "x", "value": "1"}]},  # same as original
        {"title": "B", "sections": [{"label": "y", "value": "2"}]},  # same as original
    ]
    out = capa_ppt_review_service._apply_revised_pages(base, revised)
    assert out is base  # no-op → original object


def test_apply_revised_pages_wrong_count_falls_back():
    """Revised page count mismatch -> revert to the original (structure intact)."""
    base = _base_content()
    out = capa_ppt_review_service._apply_revised_pages(base, [{"title": "A", "sections": []}])
    assert out is base  # reverted, original object returned


def test_apply_revised_pages_title_mismatch_falls_back():
    """Revised titles mismatch -> revert to the original."""
    base = _base_content()
    revised = [
        {"title": "WRONG", "sections": [{"label": "x", "value": "1R"}]},
        {"title": "B", "sections": [{"label": "y", "value": "2"}]},
    ]
    out = capa_ppt_review_service._apply_revised_pages(base, revised)
    assert out is base


def test_apply_revised_pages_section_count_mismatch_falls_back():
    """LLM deletes a section (section count changes) -> revert to the original; deleting D4 verifications etc. is not allowed."""
    base = _base_content()
    revised = [
        {"title": "A", "sections": []},  # deleted the x section
        {"title": "B", "sections": [{"label": "y", "value": "2"}]},
    ]
    out = capa_ppt_review_service._apply_revised_pages(base, revised)
    assert out is base


def test_apply_revised_pages_label_changed_falls_back():
    """LLM changes a label -> revert to the original (labels may not change)."""
    base = _base_content()
    revised = [
        {"title": "A", "sections": [{"label": "CHANGED", "value": "1R"}]},
        {"title": "B", "sections": [{"label": "y", "value": "2"}]},
    ]
    out = capa_ppt_review_service._apply_revised_pages(base, revised)
    assert out is base


def test_apply_revised_pages_added_section_falls_back():
    """LLM adds a section (with invented facts) -> section count changes -> revert to the original."""
    base = _base_content()
    revised = [
        {"title": "A", "sections": [{"label": "x", "value": "1"}, {"label": "fabricated", "value": "fake"}]},
        {"title": "B", "sections": [{"label": "y", "value": "2"}]},
    ]
    out = capa_ppt_review_service._apply_revised_pages(base, revised)
    assert out is base


async def test_correction_empties_d_page_falls_back_via_rule_revalidation(
    db, admin_user, default_factory, monkeypatch
):
    """LLM correction empties a D page value -> _apply accepts the structure (labels/count unchanged) but the rule re-check fails -> revert to the original."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    base = await capa_ppt_service.generate_content(db, capa.report_id)
    # build a revision "structurally valid but D3 value emptied": keep labels/count, only empty D3's value
    revised_pages = []
    for p in base.pages:
        secs = []
        for s in p.sections:
            val = "" if p.title == "D3 Containment" else s["value"]
            secs.append({"label": s["label"], "value": val})
        revised_pages.append({"title": p.title, "sections": secs})

    review_calls = {"n": 0}

    async def _mock(pc, prompt, response_schema):
        if "passed" in response_schema.get("properties", {}):
            review_calls["n"] += 1
            return {"passed": review_calls["n"] >= 2, "issues": ["i"], "suggestions": ["s"]}
        return {"pages": revised_pages}  # correction empties D3

    monkeypatch.setattr(provider_adapter, "complete_json", _mock)
    content, review = await capa_ppt_review_service.review_and_correct(
        db, capa.report_id, _PC(), "public",
    )
    # correction empties D3 -> rule re-check fails -> revert to the original (D3 still non-empty) -> the final review sees the original
    d3 = next(p for p in content.pages if p.title == "D3 Containment")
    assert d3.sections[0]["value"] == "d3", "the correction emptying D3 must be rejected by the rule re-check and reverted"


async def test_corrected_content_forced_needs_review_not_passed(
    db, admin_user, default_factory, monkeypatch
):
    """LLM correction adopted (structurally valid, rules pass, but facts such as the D8 closure are falsified) + the LLM judges itself in later rounds passed
    → -> still forced to needs_review (never passed automatically), the report flags manual review (§101 "no invented data")."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    base = await capa_ppt_service.generate_content(db, capa.report_id)
    # falsify the D8 closure: labels/count/structure kept, rule check passes (non-empty), but the value is invented text
    revised_pages = []
    for p in base.pages:
        secs = [
            {"label": s["label"], "value": ("Invented customer confirmed acceptance" if p.title == "D8 Closure" else s["value"])}
            for s in p.sections
        ]
        revised_pages.append({"title": p.title, "sections": secs})

    review_calls = {"n": 0}

    async def _mock(pc, prompt, response_schema):
        if "passed" in response_schema.get("properties", {}):
            review_calls["n"] += 1
            return {"passed": review_calls["n"] >= 2, "issues": [], "suggestions": ["Add closure confirmation"]}
        return {"pages": revised_pages}  # correction falsifies D8

    monkeypatch.setattr(provider_adapter, "complete_json", _mock)
    content, review = await capa_ppt_review_service.review_and_correct(
        db, capa.report_id, _PC(), "public",
    )
    # round 2 the LLM judges passed, but since the content was LLM-corrected -> forced needs_review, never passed
    assert review.status == "needs_review", "content adopted from LLM correction must not be marked automatically passed"
    assert review.rounds == 2
    d8 = next(p for p in content.pages if p.title == "D8 Closure")
    assert "Invented customer confirmed acceptance" in d8.sections[0]["value"]  # correction adopted (content changed)
    assert any("a human must confirm" in i for i in review.report["issues"]), "the report must flag manual review"


async def test_uncorrected_pass_still_passed(db, admin_user, default_factory, monkeypatch):
    """No correction (passes in the first round, DB-faithful content) -> may still pass (no collateral damage: only corrected content forces needs_review)."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)

    async def _mock(pc, prompt, response_schema):
        return {"passed": True, "issues": [], "suggestions": []}

    monkeypatch.setattr(provider_adapter, "complete_json", _mock)
    content, review = await capa_ppt_review_service.review_and_correct(
        db, capa.report_id, _PC(), "public",
    )
    assert review.status == "passed"
    assert review.rounds == 1


async def test_noop_rewrite_not_flagged_corrected(db, admin_user, default_factory, monkeypatch):
    """LLM returned unchanged (all values unchanged, valid structure) -> no-op, not counted as a correction -> a later pass is still passed (no forced needs_review)."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    base = await capa_ppt_service.generate_content(db, capa.report_id)
    # returned unchanged: pages/sections/values identical
    revised_pages = [
        {"title": p.title, "sections": [{"label": s["label"], "value": s["value"]} for s in p.sections]}
        for p in base.pages
    ]
    review_calls = {"n": 0}

    async def _mock(pc, prompt, response_schema):
        if "passed" in response_schema.get("properties", {}):
            review_calls["n"] += 1
            return {"passed": review_calls["n"] >= 2, "issues": ["i"], "suggestions": ["s"]}
        return {"pages": revised_pages}  # returned unchanged (no-op)

    monkeypatch.setattr(provider_adapter, "complete_json", _mock)
    content, review = await capa_ppt_review_service.review_and_correct(
        db, capa.report_id, _PC(), "public",
    )
    assert review.status == "passed", "no-op rewrite must not force needs_review"
    assert review.rounds == 2


async def test_correction_llm_failure_falls_back_not_500(db, admin_user, default_factory, monkeypatch):
    """Correction LLM error -> revert to the original (no 500), review report kept; finally needs_review."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)

    async def _mock(pc, prompt, response_schema):
        if "passed" in response_schema.get("properties", {}):
            return {"passed": False, "issues": ["i"], "suggestions": ["s"]}
        raise RuntimeError("correction boom")  # correction error

    monkeypatch.setattr(provider_adapter, "complete_json", _mock)
    content, review = await capa_ppt_review_service.review_and_correct(
        db, capa.report_id, _PC(), "public",
    )
    # correction error not propagated; all 3 review rounds fail -> needs_review + report
    assert review.status == "needs_review"
    assert review.report == {"issues": ["i"], "suggestions": ["s"]}


async def test_llm_exception_raises_failed(db, admin_user, default_factory, monkeypatch):
    """LLM runtime error (not "not configured") -> the review loop must fail (raise), not degrade to needs_review (story §92)."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)

    async def _boom(pc, prompt, response_schema):
        raise RuntimeError("boom")

    monkeypatch.setattr(provider_adapter, "complete_json", _boom)
    with pytest.raises(RuntimeError):
        await capa_ppt_review_service.review_and_correct(
            db, capa.report_id, _PC(), "public",
        )


async def test_skill_not_configured_reports_config_issue(db, admin_user, default_factory, monkeypatch):
    """skill not configured (get_by_name returns None) -> needs_review + concrete configuration problem reported (not disguised as an LLM error)."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)

    async def _no_skill(db, tenant_schema, name):
        return None

    monkeypatch.setattr(agent_review_skill_service, "get_by_name", _no_skill)
    # complete_json must not be called (short-circuit when skill is None)
    async def _should_not_call(pc, prompt, response_schema):
        raise AssertionError("complete_json should not be called when skill is None")

    monkeypatch.setattr(provider_adapter, "complete_json", _should_not_call)
    content, review = await capa_ppt_review_service.review_and_correct(
        db, capa.report_id, _PC(), "public",
    )
    assert review.status == "needs_review"
    assert review.rounds == 0
    assert review.report is not None
    assert any("skill" in i.lower() for i in review.report["issues"])
