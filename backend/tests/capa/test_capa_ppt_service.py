import uuid
from datetime import UTC, date, datetime

import pytest
from pptx import Presentation  # python-pptx read-back assertions

from app.models.capa import CAPAEightD, CapaRootCauseVerification
from app.models.supplier import Supplier
from app.models.supplier_risk import SupplierRiskAlert
from app.services import capa_ppt_service

pytestmark = pytest.mark.requires_db


async def _make_capa(db, factory_id, user_id, doc_no="8D-PPT-001"):
    capa = CAPAEightD(
        report_id=uuid.uuid4(), document_no=doc_no, title="8D test report",
        product_line_code="DC-DC-100", factory_id=factory_id, created_by=user_id,
        status="D8_CLOSURE",
        d2_description="Problem description text", d3_interim="Containment actions", d4_root_cause="Root cause",
        d5_correction="Permanent actions", d6_verification="Verification", d7_prevention="Prevention", d8_closure="Closure",
        d1_team=[{"name": "J. Smith", "role": "Owner"}],
    )
    db.add(capa)
    await db.flush()
    return capa


async def test_generate_content_returns_11_pages(db, admin_user, default_factory):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    content = await capa_ppt_service.generate_content(db, capa.report_id)
    assert len(content.pages) == 11
    assert content.pages[0].title == "Cover"
    assert content.pages[2].title == "D2 Problem description"
    # D4 contains the root_cause_verifications field (empty list, no verification records)
    assert content.root_cause_verifications == []


async def test_generate_content_empty_linkages_render_explicit_appendix_rows(db, admin_user, default_factory):
    """Without FMEA, SCAR or risk alert links the appendix still shows all three as "none"."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    content = await capa_ppt_service.generate_content(db, capa.report_id)

    appendix = next(page for page in content.pages if page.title == "Linked appendix")
    sections = {section["label"]: section["value"] for section in appendix.sections}
    assert sections == {
        "Linked FMEA nodes": "none",
        "SCAR": "none",
        "Risk alert": "none",
    }


async def test_generate_content_with_verification_and_evidence(db, admin_user, default_factory):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    db.add(CapaRootCauseVerification(
        verification_id=uuid.uuid4(), capa_id=capa.report_id, factory_id=default_factory.id,
        root_cause_text="Root cause A", method="reproduction", result="Reproduced successfully", is_verified=True,
        conclusion="passed",
        evidence_attachments=[{"filename": "evidence.png", "content_type": "image/png"}],
    ))
    await db.flush()
    content = await capa_ppt_service.generate_content(db, capa.report_id)
    assert len(content.root_cause_verifications) == 1
    ev = content.root_cause_verifications[0]
    assert ev["evidence_attachments"] == [{"filename": "evidence.png", "content_type": "image/png"}]


async def test_generate_content_with_linked_risk_alert(db, admin_user, default_factory):
    """The linked appendix contains supplier risk alerts (model SupplierRiskAlert in app.models.supplier_risk)."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    # a supplier must exist first (FK; NOT NULL: supplier_no/factory_id/name/short_name/created_by)
    sup = Supplier(supplier_id=uuid.uuid4(), supplier_no="S001", name="S",
                   short_name="S", factory_id=default_factory.id, created_by=admin_user.user_id)
    db.add(sup)
    await db.flush()
    alert_id = uuid.uuid4()
    db.add(SupplierRiskAlert(
        alert_id=alert_id, supplier_id=sup.supplier_id, factory_id=default_factory.id,
        risk_level="high", risk_score=80, quality_score=70, delivery_score=60, compliance_score=90,
        rule_results={}, alert_type="initial", status="open",
        linked_capa_id=capa.report_id, snapshot_date=date(2026, 7, 8),
    ))
    await db.flush()
    content = await capa_ppt_service.generate_content(db, capa.report_id)
    assert len(content.linked_risk_alerts) == 1
    alert = content.linked_risk_alerts[0]
    assert alert["risk_level"] == "high"
    # story §40/§71 requires "alert number and status" -- the identifier must be present
    assert alert["alert_id"] == str(alert_id)


async def test_d1_team_renders_member_names_not_dict_repr(db, admin_user, default_factory):
    """D1 The D1 team page must render member names/roles as readable text, not a str(dict) {'name':...} literal."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    capa.d1_team = [{"name": "J. Smith", "role": "Owner"}, {"name": "M. Miller", "role": "Engineer"}]
    await db.flush()
    content = await capa_ppt_service.generate_content(db, capa.report_id)
    d1_values = [s["value"] for s in content.pages[1].sections]
    joined = " ".join(d1_values)
    assert "J. Smith" in joined and "M. Miller" in joined
    assert "{'name'" not in joined and "\"name\"" not in joined  # no dict literal allowed


async def test_render_pptx_returns_valid_pptx(db, admin_user, default_factory):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    content = await capa_ppt_service.generate_content(db, capa.report_id)
    meta = capa_ppt_service.ExportMeta(
        export_id=uuid.uuid4(), version="20260708T143022Z",
        generated_at=datetime.now(UTC), generated_by=admin_user.user_id,
    )
    pptx_bytes = capa_ppt_service.render_pptx(content, meta, "passed", 1)
    assert isinstance(pptx_bytes, bytes) and len(pptx_bytes) > 0
    # read back and assert 11 pages
    import io
    prs = Presentation(io.BytesIO(pptx_bytes))
    assert len(prs.slides) == 11
    # every page uses the Blank layout (slide_layouts[6]) -- no title placeholder (avoids duplicating the hand-drawn title text box)
    for slide in prs.slides:
        assert list(slide.placeholders) == [], "Blank layout must not have placeholders (Title Only would add an empty title placeholder)"


async def test_validate_ppt_content_missing_page(db, admin_user, default_factory):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    content = await capa_ppt_service.generate_content(db, capa.report_id)
    content.pages = content.pages[:10]  # broken: one page missing
    issues = capa_ppt_service._validate_ppt_content(content, capa)
    assert any("11" in i or "pages" in i for i in issues)


async def test_validate_ppt_content_complete(db, admin_user, default_factory):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    content = await capa_ppt_service.generate_content(db, capa.report_id)
    issues = capa_ppt_service._validate_ppt_content(content, capa)
    assert issues == []


async def test_validate_ppt_content_empty_d3_value(db, admin_user, default_factory):
    """d3_interim empty string -> D3 page section value blank -> an issue must be returned (not just checking the sections list)."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    capa.d3_interim = ""  # _make_capa default d3_interim="Containment actions", cleared
    await db.flush()
    content = await capa_ppt_service.generate_content(db, capa.report_id)
    # D3 page sections non-empty (contains {"label":"Actions","value":""}) but value blank
    assert content.pages[3].sections, "sanity: sections list is non-empty"
    issues = capa_ppt_service._validate_ppt_content(content, capa)
    assert any("D3" in i for i in issues)


async def test_validate_ppt_content_empty_d1_team(db, admin_user, default_factory):
    """d1_team empty list -> D1 page sections=[] -> an issue must be returned (8D semantics: a closure report needs a team, consistent with the seeded review criterion D1-D8 non-empty)."""
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    capa.d1_team = []  # _make_capa default d1_team=[{"name":"J. Smith","role":"Owner"}], cleared
    await db.flush()
    content = await capa_ppt_service.generate_content(db, capa.report_id)
    # D1 page (idx 1) sections is an empty list
    assert content.pages[1].sections == [], "sanity: D1 sections empty"
    issues = capa_ppt_service._validate_ppt_content(content, capa)
    assert any("D1" in i for i in issues)
