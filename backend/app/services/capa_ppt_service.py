"""8D report PPT generation service (US-E2E-01.10).

generate_content assembles PptContent (no pptx rendering); render_pptx renders once.
The review only works on PptContent; the final pptx is rendered once in the API layer after the review.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO

from pptx import Presentation
from pptx.util import Inches, Pt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.i18n import request_language, translate
from app.models.capa import (
    CapaD7NodeAction,
    CAPAEightD,
    CapaPptExport,
    CapaRootCauseVerification,
)


@dataclass
class PptPage:
    title: str
    sections: list[dict]  # [{label, value}]


@dataclass
class PptContent:
    capa_id: uuid.UUID
    pages: list[PptPage]
    linked_fmea_node: dict | None
    linked_scars: list[dict]
    linked_risk_alerts: list[dict]
    root_cause_verifications: list[dict]  # each with evidence_attachments


@dataclass
class ExportMeta:
    export_id: uuid.UUID
    version: str
    generated_at: datetime
    generated_by: uuid.UUID


def _format_team_member(m) -> str:
    """d1_team Render d1_team members as readable text (name/role) instead of a str(dict) literal."""
    if isinstance(m, dict):
        name = m.get("name", "")
        role = m.get("role", "")
        return f"{name} ({role})" if role else str(name)
    return str(m)


async def generate_content(db: AsyncSession, capa_id: uuid.UUID, *, scope=None) -> PptContent:
    """Assemble PptContent from stored data (no pptx rendering)."""
    capa = await db.get(CAPAEightD, capa_id)
    if capa is None:
        raise ValueError("CAPA does not exist")

    from app.services.capa_d5_measures import full_d5_material, complete_d5_text
    material = await full_d5_material(db, capa, scope=scope)
    d5_text = complete_d5_text(capa.d5_correction, material)

    # D4 verification records (with evidence_attachments)
    verifs = (await db.execute(select(CapaRootCauseVerification).where(
        CapaRootCauseVerification.capa_id == capa_id
    ))).scalars().all()
    root_cause_verifications = [
        {
            "root_cause_text": v.root_cause_text,
            "method": v.method,
            "result": v.result,
            "is_verified": v.is_verified,
            "evidence_attachments": v.evidence_attachments or [],
        }
        for v in verifs
    ]

    # D7 node-actions
    d7_actions = (await db.execute(select(CapaD7NodeAction).where(
        CapaD7NodeAction.capa_id == capa_id
    ))).scalars().all()
    d7_list = [
        {"failure_mode": a.failure_mode_node_id, "action": a.action,
         "prevention_control": a.prevention_control_name_after}
        for a in d7_actions
    ]

    # linked FMEA node details
    linked_fmea_node = await _load_linked_fmea_node(db, capa)

    # linked SCAR / supplier risk alerts
    linked_scars = await _load_linked_scars(db, capa)
    linked_risk_alerts = await _load_linked_risk_alerts(db, capa)

    pages = [
        PptPage("Cover", [
            {"label": "8D No.", "value": capa.document_no},
            {"label": "Title", "value": capa.title},
            {"label": "Severity", "value": capa.severity},
            {"label": "Product line", "value": capa.product_line_code},
            {"label": "Initiator", "value": str(capa.created_by)},
            {"label": "Status", "value": capa.status},
            {"label": "Date", "value": str(capa.created_at)},
        ]),
        PptPage("D1 Team", [{"label": "Members", "value": _format_team_member(m)} for m in (capa.d1_team or [])]),
        PptPage("D2 Problem description", [{"label": "Description", "value": capa.d2_description or ""}]),
        PptPage("D3 Containment", [{"label": "Actions", "value": capa.d3_interim or ""}]),
        PptPage("D4 Root cause analysis", [
            {"label": "Root cause", "value": capa.d4_root_cause or ""},
            *[{"label": f"Verification {i+1}", "value": f"{v['method']}/{v['result']}/verified={v['is_verified']}/attachments={[a['filename'] for a in v['evidence_attachments']]}"}
              for i, v in enumerate(root_cause_verifications)],
        ]),
        PptPage("D5 Permanent corrective actions", [{"label": "Actions", "value": d5_text}]),
        PptPage("D6 Implementation verification", [{"label": "Verification", "value": capa.d6_verification or ""}]),
        PptPage("D7 Prevent recurrence", [
            {"label": "Prevention", "value": capa.d7_prevention or ""},
            *[{"label": f"node-action{i+1}", "value": str(a)} for i, a in enumerate(d7_list)],
        ]),
        PptPage("D8 Closure", [{"label": "Conclusion", "value": capa.d8_closure or ""}]),
        PptPage("Linked appendix", [
            {"label": "Linked FMEA nodes", "value": str(linked_fmea_node) if linked_fmea_node else "none"},
            *([{"label": "SCAR", "value": "none"}] if not linked_scars else
              [{"label": f"SCAR{i+1}", "value": str(s)} for i, s in enumerate(linked_scars)]),
            *([{"label": "Risk alert", "value": "none"}] if not linked_risk_alerts else
              [{"label": f"Risk alert {i+1}", "value": str(r)} for i, r in enumerate(linked_risk_alerts)]),
        ]),
        PptPage("Generation info", []),  # placeholder, filled with meta + review in render_pptx
    ]
    # Later material queries may wait after the initial D5 projection.
    if material != await full_d5_material(db, capa, scope=scope):
        raise PermissionError('D5_FULL_MATERIAL_UNAVAILABLE')
    return PptContent(
        capa_id=capa_id, pages=pages,
        linked_fmea_node=linked_fmea_node, linked_scars=linked_scars,
        linked_risk_alerts=linked_risk_alerts, root_cause_verifications=root_cause_verifications,
    )


async def _load_linked_fmea_node(db: AsyncSession, capa) -> dict | None:
    """Extract the linked failure mode node details from fmea_ref_id + fmea_node_id."""
    if capa.fmea_ref_id is None or capa.fmea_node_id is None:
        return None
    from app.models.fmea import FMEADocument
    fmea = await db.get(FMEADocument, capa.fmea_ref_id)
    if fmea is None:
        return {"deleted": True, "fmea_ref_id": str(capa.fmea_ref_id)}
    # extract the node from graph_data (simple: iterate nodes to find the matching id)
    graph = fmea.graph_data or {}
    for node in graph.get("nodes", []):
        if node.get("id") == capa.fmea_node_id:
            return {"fmea_document_no": fmea.document_no, "node": node}
    return {"fmea_document_no": fmea.document_no, "node_id": capa.fmea_node_id, "found": False}


async def _load_linked_scars(db: AsyncSession, capa) -> list[dict]:
    """Reverse lookup SupplierSCAR.capa_ref_id == capa_id (model in app.models.supplier:178)."""
    from app.models.supplier import SupplierSCAR
    rows = (await db.execute(select(SupplierSCAR).where(SupplierSCAR.capa_ref_id == capa.report_id))).scalars().all()
    return [{"scar_no": r.scar_no, "status": r.status, "description": r.description} for r in rows]


async def _load_linked_risk_alerts(db: AsyncSession, capa) -> list[dict]:
    """Reverse lookup SupplierRiskAlert.linked_capa_id == capa_id (model in app.models.supplier_risk)."""
    from app.models.supplier_risk import SupplierRiskAlert
    rows = (await db.execute(select(SupplierRiskAlert).where(SupplierRiskAlert.linked_capa_id == capa.report_id))).scalars().all()
    return [{"alert_id": str(r.alert_id), "risk_level": r.risk_level, "status": r.status} for r in rows]


# Page titles/labels of the exported deck, rendered in the request's UI language.
_PPT_TEXT = {
    "Cover": ("Deckblatt", "Cover"), "D1 Team": ("D1 Team", "D1 Team"),
    "D2 Problem description": ("D2 Problembeschreibung", "D2 Problem description"),
    "D3 Containment": ("D3 Sofortmaßnahmen", "D3 Containment"), "D4 Root cause analysis": ("D4 Ursachenanalyse", "D4 Root cause analysis"),
    "D5 Permanent corrective actions": ("D5 Abstellmaßnahmen", "D5 Permanent corrective actions"),
    "D6 Implementation verification": ("D6 Wirksamkeitsprüfung", "D6 Implementation verification"),
    "D7 Prevent recurrence": ("D7 Wiederholung verhindern", "D7 Prevent recurrence"), "D8 Closure": ("D8 Abschluss", "D8 Closure"),
    "Linked appendix": ("Anhang Verknüpfungen", "Linked appendix"), "Generation info": ("Erstellungsinformationen", "Generation info"),
    "none": ("keine", "none"),
}


def _tr(text: str) -> str:
    lang = request_language.get()
    hit = _PPT_TEXT.get(text)
    if hit and lang in ("de", "en"):
        return hit[0 if lang == "de" else 1]
    return translate(text, lang)


def _tr_meta(version, review_status, review_rounds) -> str:
    lang = request_language.get()
    if lang == "de":
        return f"Version: {version} | Prüfstatus: {review_status} | Prüfrunden: {review_rounds}"
    if lang == "en":
        return f"Version: {version} | Review status: {review_status} | Review rounds: {review_rounds}"
    return f"Version: {version} | Review status: {review_status} | Review rounds: {review_rounds}"


def render_pptx(
    content: PptContent, meta: ExportMeta, review_status: str, review_rounds: int,
) -> bytes:
    """Render the final pptx from PptContent + meta + review in one go. Page 11 is rendered directly with the known review_status."""
    prs = Presentation()
    # use the default slide layout (blank)
    for page in content.pages:
        slide = prs.slides.add_slide(prs.slide_layouts[6])  # 6 = blank(no title placeholder, avoids duplicating the hand-drawn title text box)
        title_box = slide.shapes.add_textbox(Inches(0.5), Inches(0.3), Inches(9), Inches(0.6))
        title_box.text_frame.text = _tr(page.title)
        title_box.text_frame.paragraphs[0].runs[0].font.size = Pt(28)
        body_box = slide.shapes.add_textbox(Inches(0.5), Inches(1.2), Inches(9), Inches(5))
        tf = body_box.text_frame
        for i, sec in enumerate(page.sections):
            p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
            p.text = f"{_tr(sec['label'])}: {_tr(sec['value'])}"
            p.font.size = Pt(14)
        # page 11 "Generation info" is filled with meta + review
        if page.title == "Generation info":
            p = tf.add_paragraph()
            p.text = _tr_meta(meta.version, review_status, review_rounds)
            p.font.size = Pt(12)
    output = BytesIO()
    prs.save(output)
    return output.getvalue()


def _validate_ppt_content(content: PptContent, capa) -> list[str]:
    """Built-in rule check: 11 pages, every D step non-empty, linked appendix consistent. No LLM call."""
    issues = []
    if len(content.pages) != 11:
        issues.append(f"Expected 11 pages, got {len(content.pages)}")
    # D1-D8 section values of every page non-empty (matches the seeded review criterion "D1-D8 pages not empty")
    # D1: capa.d1_team or [] empty list -> sections=[] -> issue (8D semantics: a closure report needs a team)
    # D2-D8: generate_content creates {"label":"Actions","value":""} from `capa.d3_interim or ""`,
    # sections list non-empty but value blank -> must check value.strip(), otherwise empty content passes the check.
    for idx, label in [(1, "D1"), (2, "D2"), (3, "D3"), (4, "D4"), (5, "D5"), (6, "D6"), (7, "D7"), (8, "D8")]:
        if idx < len(content.pages):
            page = content.pages[idx]
            if not page.sections or all(
                not str(s.get("value", "")).strip() for s in page.sections
            ):
                issues.append(f"{label} page content is empty")
    # linked appendix: fmea_ref_id present but linked_fmea_node is None
    if capa.fmea_ref_id is not None and content.linked_fmea_node is None:
        issues.append("fmea_ref_id is set but the linked appendix lacks the linked FMEA node")
    return issues


async def get_export(db: AsyncSession, export_id: uuid.UUID, capa_id: uuid.UUID) -> CapaPptExport | None:
    """Load the PPT generation record (for GET /ppt-exports/{id} to read back the review report)."""
    return (await db.execute(select(CapaPptExport).where(
        CapaPptExport.export_id == export_id, CapaPptExport.capa_id == capa_id,
    ))).scalar_one_or_none()
