"""Review a passed D4 verification in D5 without editing or duplicating it."""
from datetime import UTC, datetime
import hmac

from sqlalchemy import select, text

from app.config import settings
from app.core.permissions import Module, PermissionLevel
from app.models.capa import CapaRootCauseVerification as Verification
from app.models.capa_d4_delivery import CapaD4RootCauseSourceProof as Proof
from app.schemas.agent_d4_text import SourceDeclaration
from app.schemas.capa_verification import D5SourceItem, D5SourceReview
from app.services import capa_d4_provenance as provenance
from app.services.agent.permissions.derived_sources import SourceRevisionConflict, SourceUnavailable
from app.services.agent_runtime.control_authority_fence import lock_employee_acl
from app.services.agent_runtime.d4_text_delivery import _digest
from app.services.capa_current_access import current_capa_access, current_capa_actor_target
from app.services.capa_d4_material import (
    authorize_root, bump_material, material_version, require_root_freshness,
)
from app.services.capa_entry_switch import admit, require_generation_enabled
from app.services.capa_legacy_capture import require_ordinary_capture_material
from app.services.capa_r6_delivery import controlled_root_inputs
from app.services.capa_review_guard import lock_current_material_write
from app.services.capa_verification_sources import authorize_verifications
from app.services.fmea_agent_sources import _NODES


async def _require_employee(db, scope):
    levels, _, _ = await current_capa_access(db, scope)
    if (levels.get(Module.AGENT_TASK, PermissionLevel.NONE) < PermissionLevel.CREATE
            or levels.get(Module.CAPA, PermissionLevel.NONE) < PermissionLevel.EDIT):
        raise SourceUnavailable()


async def _cause_label(db, source):
    # A bounded projection of the exact node the employee is declaring.
    node = await db.scalar(text(_NODES + """
        SELECT n FROM nodes WHERE octet_length(n::text) <= 65536
          AND (SELECT count(*) FROM nodes) = 1
        """), dict(fmea_id=source.fmea_id, node_id=source.node_id))
    if (not isinstance(node, dict) or _digest('openqms.fmea.failure-cause-node.v1', node) != source.version
            or not isinstance(node.get('name'), str) or not node['name'].strip()):
        raise SourceUnavailable()
    return node['name']


async def _review(db, scope, report_id, request, confirmation=None):
    actor = scope.user.user_id
    require_generation_enabled()
    await _require_employee(db, scope)
    report = await current_capa_actor_target(db, actor, report_id, PermissionLevel.EDIT)
    if report.status != 'D5_CORRECTION':
        raise SourceRevisionConflict()
    revision, sources = await authorize_root(db, actor, report_id)
    source, _ = controlled_root_inputs(sources)
    ref = dict(fmea_id=str(source.fmea_id), cause_node_id=source.node_id)

    # Match the declaration writer's order: pilot installations, report, FMEA, ACL.
    approval = await provenance.require_declaration_context(request, db, report, ref)
    report = await lock_current_material_write(db, report, actor, PermissionLevel.EDIT)
    if report.status != 'D5_CORRECTION' or report.fmea_ref_id != source.fmea_id:
        raise SourceRevisionConflict()
    await require_ordinary_capture_material(db, report_id)
    _, version = await provenance.validate_declared_source(
        db, report=report, actor_id=actor, source_ref=ref, conclusion='passed')
    await lock_employee_acl(db, (actor,))
    await _require_employee(db, scope)
    current, sources = await require_root_freshness(db, actor, report_id)
    if (current is None or current.revision_id != revision.revision_id
            or controlled_root_inputs(sources)[0].version != version
            or source.projection_id != 'fmea.failure_cause.reference.v1'):
        raise SourceRevisionConflict()
    await provenance.checked_current_revision(db, report)
    # A repair cannot overwrite a proof for this revision or revive an invalidated verification.
    if await db.scalar(select(Proof.proof_id).where(
            Proof.report_id == report_id, Proof.revision_id == current.revision_id,
            Proof.status == 'active', Proof.invalidated_at.is_(None)).limit(1)):
        raise SourceRevisionConflict()

    checks = select(Verification.verification_id).where(
        Verification.capa_id == report_id, Verification.factory_id == report.factory_id,
        Verification.conclusion == 'passed', Verification.verified_by == actor,
        Verification.created_at >= current.created_at,
    ).order_by(Verification.created_at.desc(), Verification.verification_id)
    if confirmation:
        checks = checks.where(Verification.verification_id == confirmation.verification_id)
    material = await material_version(db, report_id)
    items = []
    state = 'missing_verification'
    for vid in await db.scalars(checks):
        origins = await authorize_verifications(db, report_id, actor_id=actor, verification_id=vid)
        row = await db.get(Verification, vid, populate_existing=True)
        if row.root_cause_text != (report.d4_root_cause or '').strip():
            continue
        if row.source_ref is None:
            state = 'missing_source'
            continue
        if (row.source_ref != ref or len(origins) != 1
                or await db.scalar(select(Proof.proof_id).where(Proof.verification_id == vid).limit(1))):
            raise SourceUnavailable()
        item = dict(verification_id=str(vid), root_cause_text=row.root_cause_text,
                    method=row.method or '', result=row.result or '', cause_node_id=source.node_id,
                    cause_label=await _cause_label(db, source))
        token = _digest('openqms.d5.source-confirmation.v1', dict(
            actor=str(actor), material=material, source=ref, version=version, item=item,
            verification=provenance.verification_version(vid, row.conclusion, row.updated_at)))
        if confirmation:
            if not hmac.compare_digest(token, confirmation.token):
                raise SourceRevisionConflict()
            proof = await provenance.issue_source_proof(
                db, report=report, verification=row, actor_id=actor,
                declaration=SourceDeclaration(declares_complete_coverage=confirmation.declares_complete_coverage))
            if proof is None:
                raise SourceRevisionConflict()
            await bump_material(db, report_id)
        items.append(D5SourceItem(token=token, **item))

    await _require_employee(db, scope)
    await authorize_root(db, actor, report_id, PermissionLevel.EDIT)
    if approval and approval[1] <= datetime.now(UTC):
        raise SourceUnavailable()
    return D5SourceReview(state='confirmable' if items else state, items=items)


async def review(db, scope, report_id, request):
    if not settings.R6_GENERATION_ENABLED or not settings.AGENT_TASK_RUNTIME_ENABLED or settings.TENANT_MODE != 'dev':
        return D5SourceReview(state='unavailable', items=[])
    try:
        return await _review(db, scope, report_id, request)
    except (PermissionError, LookupError, ValueError):
        return D5SourceReview(state='unavailable', items=[])


async def confirm(db, scope, report_id, request, confirmation):
    await admit(db, 'current')
    checked = await _review(db, scope, report_id, request, confirmation)
    if checked.state != 'confirmable':
        raise SourceRevisionConflict()
    await db.commit()
    return {'source_proof_issued': True}
