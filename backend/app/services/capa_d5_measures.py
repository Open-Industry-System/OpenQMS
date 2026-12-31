"""Project D5 history by current report and complete original source authority.

Read paths select association/source metadata first. Hidden entries do not take
part in counts, pages or body queries. This service grants no write capability.
"""
from collections import defaultdict

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import JSONB

from app.models.agent_d5_command import AgentD5Command
from app.models.agent_task import AgentRun, AgentTask, AgentTaskMessage
from app.models.capa import CAPAEightD, CapaRootCauseVerification
from app.models.capa_d4_delivery import CapaD4RootCauseRevision, CapaD4RootCauseSourceProof
from app.models.capa_d5_proposal import CapaD5Measure, CapaD5Proposal, CapaD5ProposalSource
from app.schemas.capa_d5_measure import D5MeasureItem, D5MeasureList, D5ProposalItem, D5ProposalList
from app.services.agent.permissions.derived_sources import SourceUnavailable
from app.services.capa_current_access import current_capa_access, current_capa_target_metadata
from app.services import fmea_agent_sources


async def _target(db, scope, report_id, access=None):
    _, factories, lines = access if access is not None else await current_capa_access(db, scope)
    return await current_capa_target_metadata(db, report_id, factories, lines)


async def _visible_metadata(db, scope, report_id, access=None, *, proposal_ids=None):
    target = await _target(db, scope, report_id, access)
    p, command = CapaD5Proposal, AgentD5Command
    proof, revision = CapaD4RootCauseSourceProof, CapaD4RootCauseRevision
    # Independent foreign keys establish existence only. Every association must
    # match this report, task and command before any proposal text is selected.
    query = (select(p.proposal_id, p.state, p.created_at, p.revision_id, p.proof_id,
                    p.task_id, p.predecessor_id, p.correction_message_id, revision.write_path,
                    proof.verification_id, proof.factory_id, proof.product_line_code, proof.source_projection_id,
                    proof.fmea_id, proof.cause_node_id, proof.node_hmac)
        .join(command, (command.command_id == p.command_id) & (command.proposal_id == p.proposal_id)
              & (command.task_id == p.task_id))
        .join(AgentTask, (AgentTask.task_id == p.task_id) & (AgentTask.target_capa_id == p.report_id)
              & (AgentTask.factory_id == target.factory_id))
        .join(AgentRun, (AgentRun.run_id == command.run_id) & (AgentRun.task_id == p.task_id))
        .join(revision, (revision.revision_id == p.revision_id) & (revision.report_id == p.report_id))
        .join(proof, (proof.proof_id == p.proof_id) & (proof.report_id == p.report_id)
              & (proof.revision_id == p.revision_id) & (proof.field_hmac == revision.field_hmac))
        .join(CapaRootCauseVerification, (CapaRootCauseVerification.verification_id == proof.verification_id)
              & (CapaRootCauseVerification.capa_id == p.report_id))
        .where(p.report_id == report_id)
        .order_by(p.created_at, p.proposal_id))
    if proposal_ids is not None:
        query = query.where(p.proposal_id.in_(proposal_ids))
    with db.no_autoflush:
        rows = (await db.execute(query)).all()
        sources = (await db.execute(select(CapaD5ProposalSource).where(
            CapaD5ProposalSource.proposal_id.in_([r.proposal_id for r in rows])).execution_options(populate_existing=True))).scalars().all() if rows else []
    grouped = defaultdict(list)
    for source in sources:
        grouped[source.proposal_id].append(source)
    visible, source_sets = [], {}
    source_cache = {}
    for row in rows:
        all_sources = grouped[row.proposal_id]
        primary = (row.source_projection_id, row.factory_id, row.product_line_code,
                   row.fmea_id, row.cause_node_id, row.node_hmac)
        if (not all_sources or row.factory_id != target.factory_id
                or row.product_line_code != target.product_line_code
                or primary not in {(s.projection_id, s.factory_id, s.product_line_code,
                                    s.fmea_id, s.node_id, s.node_hmac) for s in all_sources}):
            continue
        if row.predecessor_id is not None:
            with db.no_autoflush:
                predecessor = await db.scalar(select(p.proposal_id).where(
                    p.proposal_id == row.predecessor_id, p.report_id == report_id,
                    p.task_id == row.task_id))
                message = await db.scalar(select(AgentTaskMessage.message_id).where(
                    AgentTaskMessage.message_id == row.correction_message_id,
                    AgentTaskMessage.task_id == row.task_id))
            if predecessor is None or message is None:
                continue
        allowed = True
        for source in all_sources:
            if source.projection_id != fmea_agent_sources.FAILURE_CAUSE_REFERENCE.source_projection_id:
                allowed = False
                break
            if source.fmea_id not in source_cache:
                try:
                    if access is None:
                        source_cache[source.fmea_id] = await fmea_agent_sources.visible_fmea_source(db, scope, source.fmea_id)
                    else:
                        from app.models.fmea import FMEADocument
                        from app.core.permissions import Module, PermissionLevel
                        levels, factories, lines = access
                        current = (await db.execute(select(FMEADocument.factory_id,
                            FMEADocument.product_line_code).where(FMEADocument.fmea_id == source.fmea_id))).one_or_none()
                        source_cache[source.fmea_id] = current if (
                            levels.get(Module.FMEA, PermissionLevel.NONE) >= PermissionLevel.VIEW
                            and current is not None
                            and (factories.accessible_factory_ids is None or current.factory_id in factories.accessible_factory_ids)
                            and (lines.mode == 'ALL' or current.product_line_code in (lines.codes or []))) else None
                except SourceUnavailable:
                    source_cache[source.fmea_id] = None
            current = source_cache[source.fmea_id]
            if (current is None or current.factory_id != source.factory_id
                    or current.product_line_code != source.product_line_code):
                allowed = False
                break
        if allowed:
            from app.models.capa_r6 import CapaR6RootRevisionBody
            controlled = await db.scalar(select(CapaR6RootRevisionBody.revision_id).where(
                CapaR6RootRevisionBody.revision_id == row.revision_id,
                CapaR6RootRevisionBody.binding_state == 'controlled'))
            if controlled is None and row.write_path.startswith('r6:'):
                any_binding = await db.scalar(select(CapaR6RootRevisionBody.revision_id).where(
                    CapaR6RootRevisionBody.revision_id == row.revision_id))
                if any_binding is None:
                    continue
            from app.services.capa_r6_delivery import task_requires_r6_sidecar
            try:
                r6_required = await task_requires_r6_sidecar(db, row.task_id)
            except PermissionError:
                continue
            if controlled is not None or r6_required:
                from app.models.agent_d5_basis import AgentD5BasisReceipt, AgentD5CommandBasis
                from app.services.capa_r6_delivery import validate_root_delivery_binding
                receipts = list(await db.scalars(select(AgentD5BasisReceipt).join(AgentD5CommandBasis,
                    AgentD5CommandBasis.receipt_id == AgentD5BasisReceipt.receipt_id).join(AgentD5Command,
                    AgentD5Command.command_id == AgentD5CommandBasis.command_id).where(
                    AgentD5Command.proposal_id == row.proposal_id)))
                if not receipts:
                    continue
                try:
                    for receipt in receipts:
                        if (receipt.report_id != report_id or receipt.revision_id != row.revision_id
                                or receipt.proof_id != row.proof_id or receipt.task_id != row.task_id):
                            raise PermissionError('D4 delivery binding unavailable')
                        await validate_root_delivery_binding(db, receipt, db.info['tenant_binding'].tenant_id, scope=scope)
                except PermissionError:
                    continue
            visible.append(row)
            source_sets[row.proposal_id] = all_sources
    return target, visible, source_sets


async def _basis_current(db, scope, target, row, sources):
    """Freshness is separate from historical read authority, never a write grant."""
    from app.config import settings
    from app.services.capa_d4_provenance import current_field_namespace, field_hmac, verification_version

    binding = db.info.get('tenant_binding')
    if binding is None:
        return False
    if scope is not None:
        from app.services.capa_d4_material import require_root_freshness
        try:
            await require_root_freshness(db, scope.user.user_id, target.report_id)
        except (PermissionError, LookupError):
            return False
    if getattr(row, 'proposal_id', None) is not None:
        from app.services.capa_r6_delivery import task_requires_r6_sidecar, validate_root_delivery_binding
        from app.models.agent_d5_basis import AgentD5BasisReceipt, AgentD5CommandBasis
        try:
            if await task_requires_r6_sidecar(db, row.task_id):
                receipts = list(await db.scalars(select(AgentD5BasisReceipt).join(AgentD5CommandBasis,
                    AgentD5CommandBasis.receipt_id == AgentD5BasisReceipt.receipt_id).join(AgentD5Command,
                    AgentD5Command.command_id == AgentD5CommandBasis.command_id).where(
                    AgentD5Command.proposal_id == row.proposal_id)))
                if not receipts:
                    return False
                for receipt in receipts:
                    await validate_root_delivery_binding(db, receipt, binding.tenant_id, scope=scope, fresh=True)
        except (PermissionError, LookupError):
            return False
    with db.no_autoflush:
        proof = await db.scalar(select(CapaD4RootCauseSourceProof).where(
            CapaD4RootCauseSourceProof.proof_id == row.proof_id).execution_options(populate_existing=True))
        # Match D4's semantic evidence contract, without its runtime-only
        # development/profile admission gates. Historical read authority above
        # deliberately does not depend on these current-evidence conditions.
        active = (await db.scalars(select(CapaD4RootCauseSourceProof.proof_id).where(
            CapaD4RootCauseSourceProof.report_id == target.report_id,
            CapaD4RootCauseSourceProof.status == 'active',
            CapaD4RootCauseSourceProof.invalidated_at.is_(None),
            CapaD4RootCauseSourceProof.tenant_generation == binding.generation))).all()
        latest = await db.scalar(select(CapaD4RootCauseRevision.revision_id).where(
            CapaD4RootCauseRevision.report_id == target.report_id).order_by(
            CapaD4RootCauseRevision.revision_no.desc()).limit(1))
        root, linked_fmea_id = (await db.execute(select(CAPAEightD.d4_root_cause,
            CAPAEightD.fmea_ref_id).where(CAPAEightD.report_id == target.report_id))).one()
        expected_source = {'fmea_id': str(proof.fmea_id), 'cause_node_id': proof.cause_node_id}
        verification = (await db.execute(select(CapaRootCauseVerification.conclusion,
            CapaRootCauseVerification.updated_at,
            (CapaRootCauseVerification.root_cause_text == (root or '').strip()).label('text_matches'),
            (CapaRootCauseVerification.source_ref == func.cast(expected_source, JSONB)).label('source_matches'))
            .where(CapaRootCauseVerification.verification_id == proof.verification_id,
                CapaRootCauseVerification.capa_id == target.report_id,
                CapaRootCauseVerification.factory_id == target.factory_id))).one_or_none()
    if (list(active) != [row.proof_id] or latest != row.revision_id
            or linked_fmea_id is None or linked_fmea_id != proof.fmea_id
            or proof.source_projection_id != fmea_agent_sources.FAILURE_CAUSE_REFERENCE.source_projection_id
            or proof.declaration_kind != 'employee_declared_complete_v1'
            or not isinstance(root, str) or not root.strip()
            or verification is None or verification.conclusion != 'passed'
            or verification.text_matches is not True or verification.source_matches is not True
            or proof.verification_version != verification_version(proof.verification_id,
                verification.conclusion, verification.updated_at)
            or proof.field_hmac != field_hmac(settings.SECRET_KEY.encode(),
                await current_field_namespace(db), target.report_id, root)):
        return False
    for source in sources:
        try:
            current = await fmea_agent_sources.visible_fmea_source(db, scope, source.fmea_id)
            if await fmea_agent_sources.failure_cause_version(db, current, source.node_id) != source.node_hmac:
                return False
        except SourceUnavailable:
            return False
    return True


def _page(rows, page, page_size):
    if page < 1 or not 1 <= page_size <= 200:
        raise ValueError('Invalid pagination')
    return rows[(page - 1) * page_size:page * page_size]


async def _read(db, scope, report_id, *, kind, page=1, page_size=20, item_id=None, task_id=None, state=None):
    access = await current_capa_access(db, scope)
    target, rows, sources = await _visible_metadata(db, scope, report_id, access)
    initial_signature = _signature(rows, sources)
    # Reader visibility precedes selector filters, counts, pages and body reads.
    if task_id is not None:
        rows = [row for row in rows if row.task_id == task_id]
    if state is not None:
        rows = [row for row in rows if row.state == state]
    if kind == 'measures':
        with db.no_autoflush:
            measures = (await db.execute(select(CapaD5Measure.measure_id, CapaD5Measure.proposal_id).where(
                CapaD5Measure.proposal_id.in_([r.proposal_id for r in rows if r.state == 'adopted'])))).all() if rows else []
        by_proposal = {m.proposal_id: m.measure_id for m in measures}
        rows = [r for r in rows if r.proposal_id in by_proposal]
        keys = {r.proposal_id: by_proposal[r.proposal_id] for r in rows}
    else:
        keys = {r.proposal_id: r.proposal_id for r in rows}
    total = len(rows)
    selected = [r for r in rows if keys[r.proposal_id] == item_id] if item_id is not None else _page(rows, page, page_size)
    if item_id is not None and not selected:
        raise LookupError('D5 item unavailable')
    items = []
    for row in selected:
        with db.no_autoflush:
            if kind == 'measures':
                from app.services.capa_d5_corrections import current_measure
                from app.services.capa_d5_correction_material import complete_material_version
                body = await current_measure(db, keys[row.proposal_id], report_id)
                from app.core.permissions import Module, PermissionLevel
                items.append(D5MeasureItem(**body, verification_id=row.verification_id,
                    can_correct=access[0].get(Module.CAPA, PermissionLevel.NONE) >= PermissionLevel.EDIT and target.status in {'D5_CORRECTION','D6_VERIFICATION','D7_PREVENTION'},
                    material_version=await complete_material_version(db, scope, report_id)))
            else:
                original_text = await db.scalar(select(CapaD5Proposal.original_text).where(
                    CapaD5Proposal.proposal_id == row.proposal_id))
                from app.core.permissions import Module, PermissionLevel
                from app.services.capa_review_guard import REVIEWED_STATES
                basis_current = await _basis_current(db, scope, target, row, sources[row.proposal_id])
                can_withdraw = (access[0].get(Module.CAPA, PermissionLevel.NONE) >= PermissionLevel.EDIT
                    and row.state == 'pending' and target.status not in REVIEWED_STATES)
                items.append(D5ProposalItem(proposal_id=row.proposal_id, task_id=row.task_id,
                    original_text=original_text, state=row.state, created_at=row.created_at,
                    basis_current=basis_current, can_withdraw=can_withdraw,
                    can_adopt=can_withdraw and target.status == 'D5_CORRECTION' and basis_current))
    legacy = None
    if kind == 'measures' and item_id is None:
        with db.no_autoflush:
            legacy = await db.scalar(select(CAPAEightD.d5_correction).where(CAPAEightD.report_id == report_id))
    # A page or detail is not a retained authority token. Recheck after loading
    # bodies as well; any changed membership requires a fresh projection.
    latest_access = await current_capa_access(db, scope)
    latest_target, latest_rows, latest_sources = await _visible_metadata(db, scope, report_id, latest_access)
    if (latest_access != access or latest_target.status != target.status
            or latest_target.factory_id != target.factory_id
            or latest_target.product_line_code != target.product_line_code
            or _signature(latest_rows, latest_sources) != initial_signature):
        raise PermissionError('D5 view changed; refresh required')
    if kind == 'measures':
        from app.services.capa_d5_corrections import current_measure_version
        for item in items:
            if item.current_version != await current_measure_version(db, item.measure_id, report_id):
                raise PermissionError('D5 measure changed; refresh required')
    if item_id is not None:
        return items[0]
    if kind == 'measures':
        return D5MeasureList(legacy_text=legacy, items=items, total=total, page=page, page_size=page_size)
    return D5ProposalList(items=items, total=total, page=page, page_size=page_size)


def _signature(rows, sources):
    return [(tuple(row), sorted((str(s.source_id), s.projection_id, str(s.factory_id),
        s.product_line_code, str(s.fmea_id), s.node_id, s.node_hmac)
        for s in sources[row.proposal_id])) for row in rows]


async def read_d5_proposals(db, scope, report_id, *, page=1, page_size=20, task_id=None, state=None):
    return await _read(db, scope, report_id, kind='proposals', page=page, page_size=page_size, task_id=task_id, state=state)


async def read_d5_measures(db, scope, report_id, *, page=1, page_size=20):
    return await _read(db, scope, report_id, kind='measures', page=page, page_size=page_size)


async def read_d5_proposal(db, scope, report_id, proposal_id):
    return await _read(db, scope, report_id, kind='proposals', item_id=proposal_id)


async def read_d5_measure(db, scope, report_id, measure_id):
    return await _read(db, scope, report_id, kind='measures', item_id=measure_id)


async def _formal_ids(db, report_id):
    # Compare against the raw persisted set. An invalid association is a reason
    # to refuse complete material, never permission to silently omit a measure.
    with db.no_autoflush:
        return (await db.execute(select(CapaD5Measure.measure_id, CapaD5Measure.proposal_id)
            .join(CapaD5Proposal, CapaD5Proposal.proposal_id == CapaD5Measure.proposal_id)
            .where(CapaD5Proposal.report_id == report_id).order_by(CapaD5Measure.measure_id))).all()


async def action_measures(db, scope, report_id, *, request=None, access=None):
    """Resolve action links under original source ACL without selecting measure text."""
    target, rows, sources = await _visible_metadata(db, scope, report_id, access)
    adopted = {row.proposal_id: row for row in rows if row.state == 'adopted'}
    visible = {item.measure_id: adopted[item.proposal_id] for item in await _formal_ids(db, report_id)
               if item.proposal_id in adopted}
    if request is not None:
        from app.services.capa_d5_corrections import current_measure_version

        row = visible.get(request.measure_id)
        if row is None:
            raise PermissionError('D5 measure unavailable')
        if row.verification_id != request.verification_id:
            raise ValueError('措施须关联采纳时已确认的根因')
        if request.expected_measure_version != await current_measure_version(db, request.measure_id, report_id):
            raise ValueError('措施已更正，请刷新后重新登记')
        if not await _basis_current(db, scope, target, row, sources[row.proposal_id]):
            raise ValueError('措施依据已变化，请重新核对')
    return {str(key): str(row.verification_id) for key, row in visible.items()}


async def require_legacy_d5_only(db, report_id):
    """Flows without item ACL/recipient support cannot claim complete material."""
    if await _formal_ids(db, report_id):
        raise PermissionError('D5_FULL_MATERIAL_UNAVAILABLE')
    from app.services.capa_d4_material import require_legacy_root_only
    await require_legacy_root_only(db, report_id)


async def full_d5_material(db, capa, *, scope=None, access=None):
    """Controlled, complete internal snapshot; never an employee list response.

    The caller provides live authority and holds the CAPA parent for decisions.
    Source scope may include other product lines, unlike legacy D4 references.
    """
    from app.services.capa_legacy_capture import authorize_bound_sources
    if scope is not None: await authorize_bound_sources(db,scope.user.user_id,capa.report_id,d_step="d5")
    formal = await _formal_ids(db, capa.report_id)
    if not formal:
        return []
    if scope is not None:
        access = await current_capa_access(db, scope)
    if access is None:
        raise PermissionError('D5_FULL_MATERIAL_UNAVAILABLE')
    _, rows, sources = await _visible_metadata(db, scope, capa.report_id, access)
    by_id = {row.proposal_id: row for row in rows if row.state == 'adopted'}
    if any(item.proposal_id not in by_id for item in formal):
        raise PermissionError('D5_FULL_MATERIAL_UNAVAILABLE')
    signature = _signature(rows, sources)
    import hashlib
    import hmac
    from app.config import settings
    material = []
    measure_versions = {}
    for item in formal:
        row = by_id[item.proposal_id]
        from app.services.capa_d5_corrections import current_measure
        from types import SimpleNamespace
        current = await current_measure(db, item.measure_id, capa.report_id)
        body = SimpleNamespace(**current)
        measure_versions[item.measure_id] = current['current_version']
        material.append(dict(measure_id=str(item.measure_id), proposal_id=str(item.proposal_id),
            final_text=body.final_text, adopted_by=str(body.adopted_by), adopted_at=body.adopted_at.isoformat(),
            text_version=hmac.new(settings.SECRET_KEY.encode(), b'openqms.d5.measure.v1\0'
                + item.measure_id.bytes + body.final_text.encode(), hashlib.sha256).hexdigest(),
            revision_id=str(row.revision_id), proof_id=str(row.proof_id),
            sources=sorted([dict(source_id=str(s.source_id), projection_id=s.projection_id,
                factory_id=str(s.factory_id), product_line_code=s.product_line_code,
                fmea_id=str(s.fmea_id), node_id=s.node_id, node_hmac=s.node_hmac)
                for s in sources[item.proposal_id]], key=lambda s: s['source_id'])))
        if current['correction_revision_id'] is not None:
            material[-1].update(correction_revision_id=str(current['correction_revision_id']),
                correction_revision_no=current['correction_revision_no'], adopted_text=current['adopted_text'])
            material[-1]['text_version'] = hmac.new(settings.SECRET_KEY.encode(),
                b'openqms.r6.d5.measure.v2\0' + item.measure_id.bytes
                + current['correction_revision_id'].bytes + str(current['correction_revision_no']).encode()
                + body.final_text.encode(), hashlib.sha256).hexdigest()
    if scope is not None:
        access = await current_capa_access(db, scope)
    _, latest, latest_sources = await _visible_metadata(db, scope, capa.report_id, access)
    if signature != _signature(latest, latest_sources) or formal != await _formal_ids(db, capa.report_id):
        raise PermissionError('D5_FULL_MATERIAL_UNAVAILABLE')
    from app.services.capa_d5_corrections import current_measure_version
    for measure_id, version in measure_versions.items():
        if version != await current_measure_version(db, measure_id, capa.report_id):
            raise PermissionError('D5_FULL_MATERIAL_UNAVAILABLE')
    return material


async def has_formal_d5(db, capa, *, allow_legacy: bool = True):
    """Business completeness is independent of an employee's filtered view."""
    if allow_legacy and (capa.d5_correction or '').strip():
        return True
    return bool(await business_measures(db, capa.report_id))


async def business_measures(db, report_id):
    from types import SimpleNamespace
    from app.core.permissions import Module, PermissionLevel
    # Qualification is server-owned and does not use an employee's projected
    # item count. Association/source integrity still applies to actual measures.
    business_access = ({Module.FMEA: PermissionLevel.VIEW},
        SimpleNamespace(accessible_factory_ids=None), SimpleNamespace(mode='ALL'))
    return await action_measures(db, None, report_id, access=business_access)


def manual_d5_text(capa):
    from app.services.capa_gate_evidence import records

    return '\n'.join(dict.fromkeys(value for value in [
        capa.d5_correction, *(a.get('description') for a in records(capa, 'corrective_actions')
                              if not a.get('measure_id'))
    ] if value))


def complete_d5_text(legacy, material):
    if not material:
        return legacy
    return '\n'.join([value for value in [legacy, *(row['final_text'] for row in material)] if value])
