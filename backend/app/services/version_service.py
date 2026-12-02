"""Version management service for FMEA documents and Control Plans.

Provides SHA-256 integrity hashing, version CRUD, rollback, and FMEA-to-CP sync.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.control_plan_version import ControlPlanVersion
from app.models.fmea import FMEADocument
from app.models.fmea_version import FMEAVersion
from app.services.control_plan_measurement_service import (
    MEASUREMENT_LINK_FIELDS,
    check_measurement_links,
    measure_plan_evidence,
    unavailable_measurement_links,
)
from app.state_machines.eightd_state import capa_open_clause

# ---------------------------------------------------------------------------
# SHA-256 helpers
# ---------------------------------------------------------------------------

def _canonical_json(data: dict | list) -> str:
    """Legacy compact JSON (kept for non-DB callers / tests).

    Version-table integrity uses compute_pg_jsonb_hash (matches the
    verify_version_hash trigger: encode(digest(jsonb::text,'sha256'),'hex')).
    """
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def compute_snapshot_hash(snapshot: dict | list) -> str:
    """Legacy compact-JSON hash. Prefer compute_pg_jsonb_hash for version rows."""
    return hashlib.sha256(_canonical_json(snapshot).encode("utf-8")).hexdigest()


async def compute_pg_jsonb_hash(db: AsyncSession, payload: dict | list) -> str:
    """SHA-256 of PostgreSQL jsonb::text — matches verify_version_hash trigger.

    Trigger sets sha256_hash = encode(digest(payload::text, 'sha256'), 'hex')
    where payload is NEW.snapshot (FMEA) or jsonb_build_object('header',...,'items',...)
    (CP). App must use the same digest so pre-insert values and post-insert
    verification agree.
    """
    result = await db.execute(
        text("SELECT encode(digest(CAST(:p AS JSONB)::text, 'sha256'), 'hex')"),
        {"p": json.dumps(payload, ensure_ascii=False)},
    )
    return result.scalar_one()


def verify_snapshot_hash(snapshot: dict | list, stored_hash: str) -> bool:
    """Legacy compact-JSON verify. Version rows should use verify_version_row_hash."""
    return compute_snapshot_hash(snapshot) == stored_hash


async def lock_version_parent(
    db: AsyncSession, doc_type: str, doc_id: uuid.UUID
) -> None:
    """Serialize version creation and audit-bound waiver decisions per document."""
    if doc_type == "control_plan":
        stmt = select(ControlPlan.cp_id).where(ControlPlan.cp_id == doc_id)
    elif doc_type == "fmea":
        stmt = select(FMEADocument.fmea_id).where(FMEADocument.fmea_id == doc_id)
    else:
        raise ValueError(f"Unsupported versioned document type: {doc_type}")
    if await db.scalar(stmt.with_for_update()) is None:
        raise ValueError(f"Version parent not found: {doc_type}/{doc_id}")


async def lock_version_parents_in_order(
    db: AsyncSession,
    documents: Iterable[tuple[str, uuid.UUID | str]],
) -> None:
    """Lock a document set deterministically for cross-service serialization."""
    try:
        identities = {
            (str(doc_type), uuid.UUID(str(doc_id)))
            for doc_type, doc_id in documents
        }
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("Invalid version parent identity") from exc
    for doc_type, doc_id in sorted(identities, key=lambda row: (row[0], str(row[1]))):
        await lock_version_parent(db, doc_type, doc_id)


# ---------------------------------------------------------------------------
# FMEA version helpers
# ---------------------------------------------------------------------------

async def _lock_fmea_for_version(db: AsyncSession, fmea: FMEADocument) -> FMEADocument:
    observed_scope = (fmea.factory_id, fmea.product_line_code)
    fresh = await db.scalar(
        select(FMEADocument)
        .where(FMEADocument.fmea_id == fmea.fmea_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if fresh is None or (fresh.factory_id, fresh.product_line_code) != observed_scope:
        raise ValueError("FMEA 的数据范围已变化，请刷新后重试")
    return fresh

async def get_latest_fmea_version(db: AsyncSession, fmea_id: uuid.UUID) -> FMEAVersion | None:
    """Return the latest (highest major.minor) version for an FMEA document."""
    result = await db.execute(
        select(FMEAVersion)
        .where(FMEAVersion.fmea_id == fmea_id)
        .order_by(FMEAVersion.major_no.desc(), FMEAVersion.minor_no.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def _create_fmea_version_no_commit(
    db: AsyncSession,
    fmea: FMEADocument,
    change_type: str,
    change_summary: str | None,
    user_id: uuid.UUID,
) -> FMEAVersion:
    """Build and stage a new FMEA version (flush, no commit).

    Callers must commit the session themselves.
    """
    await lock_version_parent(db, "fmea", fmea.fmea_id)
    latest = await get_latest_fmea_version(db, fmea.fmea_id)
    if latest is None:
        major_no, minor_no = 0, 0
    else:
        major_no, minor_no = latest.major_no, latest.minor_no

    if change_type == "approve":
        major_no += 1
        minor_no = 0
    else:
        minor_no += 1

    snapshot = fmea.graph_data
    # Content-bound hash via PG jsonb::text (matches verify_version_hash trigger)
    sha256_hash = await compute_pg_jsonb_hash(db, snapshot)

    version = FMEAVersion(
        version_id=uuid.uuid4(),
        fmea_id=fmea.fmea_id,
        factory_id=fmea.factory_id,
        major_no=major_no,
        minor_no=minor_no,
        snapshot=snapshot,
        sha256_hash=sha256_hash,
        change_summary=change_summary,
        change_type=change_type,
        created_by=user_id,
    )
    db.add(version)

    # Audit log
    db.add(AuditLog(
        table_name="fmea_versions",
        record_id=version.version_id,
        action="CREATE",
        changed_fields={
            "fmea_id": str(fmea.fmea_id),
            "version": f"v{major_no}.{minor_no}",
            "change_type": change_type,
            "change_summary": change_summary or "",
        },
        operated_by=user_id,
    ))

    await db.flush()
    await db.refresh(version)
    return version


async def create_fmea_version(
    db: AsyncSession,
    fmea: FMEADocument,
    change_type: str,
    change_summary: str | None,
    user_id: uuid.UUID,
) -> FMEAVersion:
    """Snapshot the current FMEA graph_data as a new version.

    * ``change_type == "approve"`` bumps major_no, resets minor_no to 0.
    * All other types bump minor_no.
    """
    fmea = await _lock_fmea_for_version(db, fmea)
    version = await _create_fmea_version_no_commit(db, fmea, change_type, change_summary, user_id)
    await db.commit()
    return version


async def list_fmea_versions(
    db: AsyncSession,
    fmea_id: uuid.UUID,
    page: int = 1,
    page_size: int = 20,
    major_only: bool = False,
) -> tuple[list[FMEAVersion], int]:
    """Return paginated list of FMEA versions, optionally minor_no==0 only."""
    query = select(FMEAVersion).where(FMEAVersion.fmea_id == fmea_id)
    count_query = select(func.count(FMEAVersion.version_id)).where(
        FMEAVersion.fmea_id == fmea_id
    )

    if major_only:
        query = query.where(FMEAVersion.minor_no == 0)
        count_query = count_query.where(FMEAVersion.minor_no == 0)

    query = query.order_by(FMEAVersion.major_no.desc(), FMEAVersion.minor_no.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    items = list(result.scalars().all())

    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    return items, total


async def get_fmea_version(
    db: AsyncSession,
    fmea_id: uuid.UUID,
    major_no: int,
    minor_no: int,
) -> FMEAVersion | None:
    """Return a specific FMEA version by fmea_id + major.minor."""
    result = await db.execute(
        select(FMEAVersion).where(
            FMEAVersion.fmea_id == fmea_id,
            FMEAVersion.major_no == major_no,
            FMEAVersion.minor_no == minor_no,
        )
    )
    return result.scalar_one_or_none()


async def verify_fmea_version(db: AsyncSession, version_id: uuid.UUID) -> bool:
    """Verify stored FMEA version hash (accepts PG jsonb::text or legacy compact JSON)."""
    result = await db.execute(
        select(FMEAVersion).where(FMEAVersion.version_id == version_id)
    )
    version = result.scalar_one_or_none()
    if version is None:
        raise ValueError(f"FMEA version {version_id} not found.")
    if not version.sha256_hash:
        return False
    pg_hash = await compute_pg_jsonb_hash(db, version.snapshot)
    if version.sha256_hash == pg_hash:
        return True
    # Historical rows written with compact JSON before PG-aligned trigger
    return version.sha256_hash == compute_snapshot_hash(version.snapshot)


# ---------------------------------------------------------------------------
# Control Plan version helpers
# ---------------------------------------------------------------------------

async def get_latest_cp_version(db: AsyncSession, cp_id: uuid.UUID) -> ControlPlanVersion | None:
    """Return the latest (highest major.minor) version for a Control Plan."""
    result = await db.execute(
        select(ControlPlanVersion)
        .where(ControlPlanVersion.cp_id == cp_id)
        .order_by(ControlPlanVersion.major_no.desc(), ControlPlanVersion.minor_no.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_latest_approved_cp_version(db: AsyncSession, cp: ControlPlan) -> ControlPlanVersion | None:
    return await db.scalar(select(ControlPlanVersion).where(
        ControlPlanVersion.cp_id == cp.cp_id,
        ControlPlanVersion.factory_id == cp.factory_id,
        ControlPlanVersion.change_type == "approve",
    ).order_by(ControlPlanVersion.major_no.desc(), ControlPlanVersion.minor_no.desc()).limit(1))


async def list_control_plan_versions_in_use(
    db: AsyncSession, *, factory_id: uuid.UUID | None = None,
    product_line: str | None = None, exclude_product_line: str | None = None,
    include_unpublished: bool = False,
) -> list[tuple[ControlPlan, ControlPlanVersion | None]]:
    """Pair each plan with its latest release, keeping legacy approved rows readable."""
    latest = aliased(ControlPlanVersion, select(ControlPlanVersion).where(
        ControlPlanVersion.change_type == "approve",
    ).distinct(ControlPlanVersion.cp_id).order_by(
        ControlPlanVersion.cp_id, ControlPlanVersion.major_no.desc(), ControlPlanVersion.minor_no.desc(),
    ).subquery())
    query = select(ControlPlan, latest).outerjoin(latest, (
        (latest.cp_id == ControlPlan.cp_id) & (latest.factory_id == ControlPlan.factory_id)
    )).options(selectinload(ControlPlan.items)).where(ControlPlan.status != "archived")
    if factory_id is not None:
        query = query.where(ControlPlan.factory_id == factory_id)
    if product_line is not None:
        query = query.where(ControlPlan.product_line_code == product_line)
    if exclude_product_line is not None:
        query = query.where(ControlPlan.product_line_code != exclude_product_line)
    if not include_unpublished:
        query = query.where((latest.version_id.is_not(None)) | (ControlPlan.status == "approved"))
    return [(cp, version) for cp, version in await db.execute(query)]


async def create_cp_version(
    db: AsyncSession,
    cp: ControlPlan,
    change_type: str,
    change_summary: str | None,
    user_id: uuid.UUID,
    source_fmea_version_id: uuid.UUID | None = None,
    *,
    commit: bool = True,
    revision_base_version_id: uuid.UUID | None = None,
) -> ControlPlanVersion:
    """Snapshot the current Control Plan (header + items) as a new version.

    Header snapshot captures scalar CP fields.  Items snapshot is a list of
    dicts, each preserving the ``item_id`` UUID string for identity tracking.

    * ``change_type == "approve"`` bumps major_no, resets minor_no to 0.
    * All other types bump minor_no.
    """
    await lock_version_parent(db, "control_plan", cp.cp_id)
    latest = await get_latest_cp_version(db, cp.cp_id)
    if latest is None:
        major_no, minor_no = 0, 0
    else:
        major_no, minor_no = latest.major_no, latest.minor_no

    if change_type == "approve":
        major_no += 1
        minor_no = 0
    else:
        minor_no += 1

    # Build header snapshot (scalar fields only)
    header_snapshot = {
        "document_no": cp.document_no,
        "title": cp.title,
        "fmea_ref_id": str(cp.fmea_ref_id) if cp.fmea_ref_id else None,
        "product_line_code": cp.product_line_code,
        "status": cp.status,
        "phase": cp.phase,
        "part_no": cp.part_no,
        "part_name": cp.part_name,
        "contact_info": cp.contact_info,
        "drawing_rev": cp.drawing_rev,
        "org_factory": cp.org_factory,
        "core_group": cp.core_group,
    }
    if change_type == "approve":
        header_snapshot["approved_by"] = str(cp.approved_by) if cp.approved_by else None
        header_snapshot["approved_at"] = cp.approved_at.isoformat() if cp.approved_at else None
    if revision_base_version_id:
        header_snapshot["revision_base_version_id"] = str(revision_base_version_id)

    # Build items snapshot — preserve item_id as string for identity tracking
    items_result = await db.execute(
        select(ControlPlanItem)
        .where(ControlPlanItem.cp_id == cp.cp_id)
        .order_by(ControlPlanItem.sort_order)
    )
    items = list(items_result.scalars().all())
    measurement_evidence, _, _ = await measure_plan_evidence(db, cp, items)

    items_snapshot = []
    for item in items:
        study_id, result_id = measurement_evidence.get(item.item_id, (None, None))
        items_snapshot.append({
            "item_id": str(item.item_id),
            "step_no": item.step_no,
            "process_name": item.process_name,
            "equipment": item.equipment,
            "characteristic_no": item.characteristic_no,
            "product_characteristic": item.product_characteristic,
            "process_characteristic": item.process_characteristic,
            "special_class": item.special_class,
            "specification_tolerance": item.specification_tolerance,
            "evaluation_method": item.evaluation_method,
            "sample_size": item.sample_size,
            "sample_frequency": item.sample_frequency,
            "control_method": item.control_method,
            "reaction_plan": item.reaction_plan,
            "source_fmea_node_id": item.source_fmea_node_id,
            "gauge_id": str(item.gauge_id) if item.gauge_id else None,
            "spc_chart_id": str(item.spc_chart_id) if item.spc_chart_id else None,
            "msa_study_id": str(study_id) if study_id else None,
            "msa_result_id": str(result_id) if result_id else None,
            "sort_order": item.sort_order,
        })

    # Content-bound hash via PG jsonb::text (matches verify_version_hash trigger)
    combined = {"header": header_snapshot, "items": items_snapshot}
    sha256_hash = await compute_pg_jsonb_hash(db, combined)

    version = ControlPlanVersion(
        version_id=uuid.uuid4(),
        cp_id=cp.cp_id,
        factory_id=cp.factory_id,
        major_no=major_no,
        minor_no=minor_no,
        header_snapshot=header_snapshot,
        items_snapshot=items_snapshot,
        sha256_hash=sha256_hash,
        source_fmea_version_id=source_fmea_version_id,
        change_summary=change_summary,
        change_type=change_type,
        created_by=user_id,
    )
    db.add(version)

    # Audit log
    db.add(AuditLog(
        table_name="control_plan_versions",
        record_id=version.version_id,
        action="CREATE",
        changed_fields={
            "cp_id": str(cp.cp_id),
            "version": f"v{major_no}.{minor_no}",
            "change_type": change_type,
            "change_summary": change_summary or "",
            "items_count": len(items_snapshot),
        },
        operated_by=user_id,
    ))

    if commit:
        await db.commit()
    else:
        await db.flush()
    await db.refresh(version)
    return version


async def list_cp_versions(
    db: AsyncSession,
    cp_id: uuid.UUID,
    page: int = 1,
    page_size: int = 20,
    major_only: bool = False,
) -> tuple[list[ControlPlanVersion], int]:
    """Return paginated list of CP versions, optionally minor_no==0 only."""
    query = select(ControlPlanVersion).where(ControlPlanVersion.cp_id == cp_id)
    count_query = select(func.count(ControlPlanVersion.version_id)).where(
        ControlPlanVersion.cp_id == cp_id
    )

    if major_only:
        query = query.where(ControlPlanVersion.minor_no == 0)
        count_query = count_query.where(ControlPlanVersion.minor_no == 0)

    query = query.order_by(
        ControlPlanVersion.major_no.desc(), ControlPlanVersion.minor_no.desc()
    )
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    items = list(result.scalars().all())

    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    return items, total


async def get_cp_version(
    db: AsyncSession,
    cp_id: uuid.UUID,
    major_no: int,
    minor_no: int,
) -> ControlPlanVersion | None:
    """Return a specific CP version by cp_id + major.minor."""
    result = await db.execute(
        select(ControlPlanVersion).where(
            ControlPlanVersion.cp_id == cp_id,
            ControlPlanVersion.major_no == major_no,
            ControlPlanVersion.minor_no == minor_no,
        )
    )
    return result.scalar_one_or_none()


async def verify_cp_version(db: AsyncSession, version_id: uuid.UUID) -> bool:
    """Verify stored CP version hash (accepts PG jsonb::text or legacy compact JSON)."""
    result = await db.execute(
        select(ControlPlanVersion).where(ControlPlanVersion.version_id == version_id)
    )
    version = result.scalar_one_or_none()
    if version is None:
        raise ValueError(f"Control Plan version {version_id} not found.")
    if not version.sha256_hash:
        return False
    combined = {"header": version.header_snapshot, "items": version.items_snapshot}
    pg_hash = await compute_pg_jsonb_hash(db, combined)
    if version.sha256_hash == pg_hash:
        return True
    # Historical rows written with compact JSON before PG-aligned trigger
    return version.sha256_hash == compute_snapshot_hash(combined)


# ---------------------------------------------------------------------------
# Rollback functions
# ---------------------------------------------------------------------------

async def rollback_fmea(
    db: AsyncSession,
    fmea: FMEADocument,
    target_major: int,
    target_minor: int,
    reason: str,
    user_id: uuid.UUID,
    expected_lock_version: int | None = None,
) -> FMEAVersion:
    """Roll back an FMEA document's graph_data to a previous version.

    Only allowed when the FMEA status is ``draft``.
    Creates a new version recording the rollback.
    """
    fmea = await _lock_fmea_for_version(db, fmea)
    if fmea.status != "draft":
        raise ValueError("Rollback is only allowed when FMEA status is draft.")

    if expected_lock_version is not None and fmea.lock_version != expected_lock_version:
        raise ValueError(
            "文档已被他人修改，请刷新后再试。"
        )

    target = await get_fmea_version(db, fmea.fmea_id, target_major, target_minor)
    if target is None:
        raise ValueError(f"Version v{target_major}.{target_minor} not found.")

    # Guard: check for active downstream references before overwriting graph_data
    cascade_refs: list[str] = []

    capa_result = await db.execute(
        select(CAPAEightD.report_id, CAPAEightD.document_no)
        .where(CAPAEightD.fmea_ref_id == fmea.fmea_id)
        .where(capa_open_clause(CAPAEightD.status))  # P2: 仅「未关闭」CAPA 阻断回滚；ARCHIVED 不算活动
    )
    for row in capa_result.all():
        cascade_refs.append(f"8D/CAPA {row.document_no}")

    cp_result = await db.execute(
        select(ControlPlan.cp_id, ControlPlan.document_no)
        .where(ControlPlan.fmea_ref_id == fmea.fmea_id)
        .where(ControlPlan.status != "archived")
    )
    for row in cp_result.all():
        cascade_refs.append(f"控制计划 {row.document_no}")

    if cascade_refs:
        raise ValueError(
            f"无法回退：以下 {len(cascade_refs)} 个关联文档仍在使用当前 FMEA 的节点数据，"
            f"请先处理或归档这些文档：{'、'.join(cascade_refs)}"
        )

    # Restore graph_data
    fmea.graph_data = target.snapshot
    fmea.updated_by = user_id
    fmea.lock_version = (fmea.lock_version or 0) + 1

    # Create rollback version
    summary = f"回退原因：{reason}。从 v{target_major}.{target_minor} 回退"
    version = await _create_fmea_version_no_commit(
        db, fmea, change_type="rollback", change_summary=summary, user_id=user_id,
    )

    # Audit log on the FMEA document itself
    db.add(AuditLog(
        table_name="fmea_documents",
        record_id=fmea.fmea_id,
        action="ROLLBACK",
        changed_fields={
            "target_version": f"v{target_major}.{target_minor}",
            "reason": reason,
            "new_version": f"v{version.major_no}.{version.minor_no}",
        },
        operated_by=user_id,
    ))

    await db.commit()
    await db.refresh(fmea)
    await db.refresh(version)
    return version


async def rollback_control_plan(
    db: AsyncSession,
    cp: ControlPlan,
    target_major: int,
    target_minor: int,
    reason: str,
    user_id: uuid.UUID,
    expected_lock_version: int | None = None,
) -> ControlPlanVersion:
    """Roll back a Control Plan to a previous version.

    Only allowed when status is ``draft``.
    Restores header fields and upserts items preserving original item_id UUIDs.
    """
    if cp.status != "draft":
        raise ValueError("Rollback is only allowed when control plan status is draft.")

    if expected_lock_version is not None and cp.lock_version != expected_lock_version:
        raise ValueError(
            "文档已被他人修改，请刷新后再试。"
        )

    target = await get_cp_version(db, cp.cp_id, target_major, target_minor)
    if target is None:
        raise ValueError(f"Version v{target_major}.{target_minor} not found.")

    await restore_control_plan_snapshot(db, cp, target)
    cp.updated_by = user_id
    cp.lock_version = (cp.lock_version or 0) + 1

    summary = f"回退原因：{reason}。从 v{target_major}.{target_minor} 回退"
    version = await create_cp_version(
        db, cp, change_type="rollback", change_summary=summary, user_id=user_id, commit=False,
    )
    db.add(AuditLog(
        table_name="control_plans", record_id=cp.cp_id, action="ROLLBACK",
        changed_fields={
            "target_version": f"v{target_major}.{target_minor}", "reason": reason,
            "new_version": f"v{version.major_no}.{version.minor_no}",
        },
        operated_by=user_id,
    ))
    await db.commit()
    await db.refresh(cp)
    await db.refresh(version)
    return version


async def restore_control_plan_snapshot(
    db: AsyncSession, cp: ControlPlan, target: ControlPlanVersion, *, revising: bool = False,
) -> None:
    header = target.header_snapshot
    items_snapshot = target.items_snapshot
    current_items = list(await db.scalars(select(ControlPlanItem).where(ControlPlanItem.cp_id == cp.cp_id)))
    current_by_id = {str(item.item_id): item for item in current_items}
    measurement_links = {
        snap["item_id"]: {
            field: (uuid.UUID(snap[field]) if snap[field] else None)
            if field in snap else getattr(current_by_id.get(snap["item_id"]), field, None)
            for field in MEASUREMENT_LINK_FIELDS
        }
        for snap in items_snapshot
    }
    if revising:
        unavailable = await unavailable_measurement_links(db, cp, cp.product_line_code, list(measurement_links.values()))
        for links in measurement_links.values():
            for field, item_ids in unavailable.items():
                if links[field] in item_ids:
                    links[field] = None
    else:
        await check_measurement_links(db, cp, cp.product_line_code, list(measurement_links.values()))

    if revising and "fmea_ref_id" in header:
        source_id = uuid.UUID(header["fmea_ref_id"]) if header["fmea_ref_id"] else None
        if source_id != cp.fmea_ref_id and source_id is not None:
            source = await db.get(FMEADocument, source_id)
            if source is None or (source.factory_id, source.product_line_code) != (cp.factory_id, cp.product_line_code):
                raise ValueError("已批准版本的 PFMEA 来源不可用。")
        cp.fmea_ref_id = source_id

    for field in (
        "title", "phase", "part_no", "part_name", "contact_info",
        "drawing_rev", "org_factory", "core_group",
    ):
        if field in header:
            setattr(cp, field, header[field])
    target_item_ids = set()
    for snap in items_snapshot:
        item_uid = uuid.UUID(snap["item_id"])
        target_item_ids.add(item_uid)

        existing = current_by_id.get(snap["item_id"])
        links = measurement_links[snap["item_id"]]

        if existing:
            # Update in place — preserve item_id
            existing.step_no = snap.get("step_no")
            existing.process_name = snap.get("process_name")
            existing.equipment = snap.get("equipment")
            existing.characteristic_no = snap.get("characteristic_no")
            existing.product_characteristic = snap.get("product_characteristic")
            existing.process_characteristic = snap.get("process_characteristic")
            existing.special_class = snap.get("special_class")
            existing.specification_tolerance = snap.get("specification_tolerance")
            existing.evaluation_method = snap.get("evaluation_method")
            existing.sample_size = snap.get("sample_size")
            existing.sample_frequency = snap.get("sample_frequency")
            existing.control_method = snap.get("control_method")
            existing.reaction_plan = snap.get("reaction_plan")
            existing.source_fmea_node_id = snap.get("source_fmea_node_id")
            existing.gauge_id = links["gauge_id"]
            existing.spc_chart_id = links["spc_chart_id"]
            existing.sort_order = snap.get("sort_order", 0)
        else:
            # Re-create with original item_id
            new_item = ControlPlanItem(
                item_id=item_uid,
                cp_id=cp.cp_id,
                factory_id=cp.factory_id,
                step_no=snap.get("step_no"),
                process_name=snap.get("process_name"),
                equipment=snap.get("equipment"),
                characteristic_no=snap.get("characteristic_no"),
                product_characteristic=snap.get("product_characteristic"),
                process_characteristic=snap.get("process_characteristic"),
                special_class=snap.get("special_class"),
                specification_tolerance=snap.get("specification_tolerance"),
                evaluation_method=snap.get("evaluation_method"),
                sample_size=snap.get("sample_size"),
                sample_frequency=snap.get("sample_frequency"),
                control_method=snap.get("control_method"),
                reaction_plan=snap.get("reaction_plan"),
                source_fmea_node_id=snap.get("source_fmea_node_id"),
                sort_order=snap.get("sort_order", 0),
                **links,
            )
            db.add(new_item)

    # Delete items that exist in current CP but not in the target snapshot
    for item in current_items:
        if item.item_id not in target_item_ids:
            await db.delete(item)

# ---------------------------------------------------------------------------
# FMEA-CP sync functions
# ---------------------------------------------------------------------------

# Fields on ControlPlanItem that can be synced from FMEA graph nodes
_SYNCABLE_ITEM_FIELDS = (
    "process_name",
    "equipment",
    "product_characteristic",
    "process_characteristic",
    "special_class",
    "specification_tolerance",
    "control_method",
)


async def get_fmea_version_by_id(
    db: AsyncSession, version_id: uuid.UUID,
) -> FMEAVersion | None:
    """Return an FMEA version by its version_id."""
    result = await db.execute(
        select(FMEAVersion).where(FMEAVersion.version_id == version_id)
    )
    return result.scalar_one_or_none()


def _pfmea_control_candidates(graph: dict) -> list[tuple[str, str, dict]]:
    """Project approved PFMEA functions to separate product and process checks."""
    nodes = {node["id"]: node for node in graph.get("nodes", []) if "id" in node}
    edges = graph.get("edges", [])
    links: dict[str, list[dict]] = {}
    causes_by_mode: dict[str, list[str]] = {}
    for edge in edges:
        links.setdefault(edge.get("source"), []).append(edge)
        if edge.get("type") == "CAUSE_OF":
            causes_by_mode.setdefault(edge["target"], []).append(edge["source"])

    def children(parent: str, node_type: str, relation: str) -> list[dict]:
        return [
            nodes[edge["target"]] for edge in links.get(parent, [])
            if edge.get("type") in (None, relation)
            and nodes.get(edge.get("target"), {}).get("type") == node_type
        ]

    candidates = []
    for step in nodes.values():
        if step.get("type") != "ProcessStep":
            continue
        step_id = step["id"]
        step_functions = children(step_id, "ProcessStepFunction", "HAS_FUNCTION")
        elements = children(step_id, "ProcessWorkElement", "HAS_WORK_ELEMENT")
        element_functions = [
            (element, fun) for element in elements
            for fun in children(element["id"], "ProcessWorkElementFunction", "HAS_FUNCTION")
        ]
        structured = any(fun.get("characteristics") for fun in step_functions) or any(
            fun.get("characteristics") for _, fun in element_functions
        )

        detection_controls = []
        for function in step_functions:
            for mode in children(function["id"], "FailureMode", "HAS_FAILURE_MODE"):
                sources = [*causes_by_mode.get(mode["id"], []), mode["id"]]
                for node_id in sources:
                    for control in children(node_id, "DetectionControl", "DETECTED_BY"):
                        if control.get("name"):
                            detection_controls.append(control["name"])

        base = {
            "step_no": step.get("process_number", ""),
            "process_name": step.get("name", ""),
            "control_method": "；".join(dict.fromkeys(detection_controls)) or None,
        }
        equipment = next(
            (element.get("name") for element in elements if element.get("classification") == "Machine"),
            None,
        )
        if structured:
            products = [
                characteristic for fun in step_functions for characteristic in fun.get("characteristics") or []
                if characteristic.get("kind") == "product" and characteristic.get("name")
            ]
        else:
            products = [fun for fun in step_functions if fun.get("name")]

        if not products:
            candidates.append((step_id, step_id, {**base, "equipment": equipment}))
        for index, product in enumerate(products):
            candidate_id = step_id if index == 0 else product["id"]
            candidates.append((candidate_id, step_id, {
                **base,
                "equipment": equipment,
                "product_characteristic": product["name"],
                "special_class": product.get("classification"),
                "specification_tolerance": product.get("specification"),
            }))

        for element, function in element_functions:
            if structured:
                characteristics = [
                    characteristic for characteristic in function.get("characteristics") or []
                    if characteristic.get("kind") == "process" and characteristic.get("name")
                ]
            else:
                characteristics = [function] if function.get("name") and function.get("specification") else []
            for characteristic in characteristics:
                candidates.append((characteristic["id"], step_id, {
                    **base,
                    "equipment": element.get("name") if element.get("classification") == "Machine" else equipment,
                    "process_characteristic": characteristic["name"],
                    "specification_tolerance": characteristic.get("specification"),
                }))
    return candidates


async def build_sync_preview(
    db: AsyncSession,
    cp: ControlPlan,
    fmea_version: FMEAVersion,
) -> list[dict]:
    """Build a preview of changes that would result from syncing a CP with an FMEA version.

    Returns a list of preview dicts, each with:
        item_id:          existing item UUID string, or pre-generated UUID for "add"
        source_fmea_node_id: FMEA graph node_id (always present)
        step_no:          process step number
        action:           "add" | "sync" | "delete"
        current_value:    dict of current CP item fields (None for "add")
        fmea_new_value:   dict of FMEA-derived field values
        merged_value:     proposed merged values (FMEA overwrites where non-empty)
    """
    # Load current CP items
    items_result = await db.execute(
        select(ControlPlanItem)
        .where(ControlPlanItem.cp_id == cp.cp_id)
        .order_by(ControlPlanItem.sort_order)
    )
    current_items = list(items_result.scalars().all())

    # Index existing items by source_fmea_node_id
    existing_by_node: dict[str, list[ControlPlanItem]] = {}
    for item in current_items:
        if item.source_fmea_node_id:
            existing_by_node.setdefault(item.source_fmea_node_id, []).append(item)

    previous_candidates = {}
    if cp.source_fmea_version_id is not None:
        previous_version = await get_fmea_version_by_id(db, cp.source_fmea_version_id)
        if previous_version is not None and previous_version.fmea_id == fmea_version.fmea_id:
            previous_candidates = {
                key: fields for key, _, fields in _pfmea_control_candidates(previous_version.snapshot or {})
            }

    preview: list[dict] = []
    seen_node_ids: set[str] = set()
    matched_item_ids: set[uuid.UUID] = set()

    for node_id, step_id, fmea_fields in _pfmea_control_candidates(fmea_version.snapshot or {}):
        seen_node_ids.add(node_id)
        matching = [
            item for item in existing_by_node.get(node_id, []) if item.item_id not in matched_item_ids
        ]
        if fmea_fields.get("product_characteristic"):
            matching = [item for item in matching if item.product_characteristic or not item.process_characteristic]
        if not matching and fmea_fields.get("process_characteristic"):
            matching = [
                item for item in existing_by_node.get(step_id, [])
                if item.item_id not in matched_item_ids and not item.product_characteristic
                and item.process_characteristic == fmea_fields["process_characteristic"]
            ]
        if matching:
            # Existing item — check for field differences
            item = matching[0]
            matched_item_ids.add(item.item_id)
            current_value: dict = {}
            merged_value: dict = {}
            has_changes = False

            for field in _SYNCABLE_ITEM_FIELDS:
                cur = getattr(item, field, None) or ""
                new = fmea_fields.get(field) or ""
                current_value[field] = cur or None
                previous = previous_candidates.get(node_id, {}).get(field)
                if field == "control_method" and previous == fmea_fields.get(field):
                    new = cur
                # FMEA overwrites where it has data; keep current where FMEA is empty
                merged = new if new else cur
                merged_value[field] = merged or None
                if cur != merged:
                    has_changes = True

            if has_changes:
                preview.append({
                    "item_id": str(item.item_id),
                    "source_fmea_node_id": node_id,
                    "step_no": fmea_fields["step_no"],
                    "action": "sync",
                    "current_value": current_value,
                    "fmea_new_value": fmea_fields,
                    "fmea_previous_value": previous_candidates.get(node_id),
                    "merged_value": merged_value,
                })
        else:
            # New FMEA node — propose "add" with stable UUID
            preview.append({
                "item_id": str(uuid.uuid5(cp.cp_id, f"{fmea_version.version_id}:{node_id}")),
                "source_fmea_node_id": node_id,
                "step_no": fmea_fields["step_no"],
                "action": "add",
                "current_value": None,
                "fmea_new_value": fmea_fields,
                "merged_value": fmea_fields,
            })

    # Items with source_fmea_node_id that no longer exist in the FMEA graph
    for item in current_items:
        if item.source_fmea_node_id and item.source_fmea_node_id not in seen_node_ids:
            preview.append({
                "item_id": str(item.item_id),
                "source_fmea_node_id": item.source_fmea_node_id,
                "step_no": item.step_no,
                "action": "delete",
                "current_value": {
                    f: getattr(item, f, None) for f in _SYNCABLE_ITEM_FIELDS
                },
                "fmea_new_value": None,
                "merged_value": None,
            })

    return preview


async def apply_sync_preview(
    db: AsyncSession,
    cp: ControlPlan,
    fmea_version: FMEAVersion,
    accepted_item_ids: list[str],
    user_id: uuid.UUID,
    *,
    keep_partial: bool = False,
) -> ControlPlanVersion:
    """Apply accepted sync preview items to the control plan.

    For each preview_item:
      - "add": create ControlPlanItem with the pre-generated UUID and source_fmea_node_id
      - "sync": update existing item fields
      - "delete": remove the item

    Then create a CP version with change_type="fmea_sync".
    """
    preview = await build_sync_preview(db, cp, fmea_version)
    accepted_set = set(accepted_item_ids)
    offered_ids = {item["item_id"] for item in preview}
    if not accepted_set or not accepted_set.issubset(offered_ids):
        raise ValueError("所选同步项已变化，请重新获取预览")

    for preview_item in preview:
        item_id_str = preview_item["item_id"]
        if item_id_str not in accepted_set:
            continue

        action = preview_item["action"]
        merged = preview_item["merged_value"] or {}

        if action == "add":
            new_item = ControlPlanItem(
                item_id=uuid.UUID(item_id_str),
                cp_id=cp.cp_id,
                factory_id=cp.factory_id,
                step_no=preview_item.get("step_no"),
                process_name=merged.get("process_name"),
                equipment=merged.get("equipment"),
                product_characteristic=merged.get("product_characteristic"),
                process_characteristic=merged.get("process_characteristic"),
                special_class=merged.get("special_class"),
                specification_tolerance=merged.get("specification_tolerance"),
                control_method=merged.get("control_method"),
                source_fmea_node_id=preview_item["source_fmea_node_id"],
            )
            db.add(new_item)

        elif action == "sync":
            result = await db.execute(
                select(ControlPlanItem).where(
                    ControlPlanItem.item_id == uuid.UUID(item_id_str)
                )
            )
            item = result.scalar_one_or_none()
            if item:
                for field in _SYNCABLE_ITEM_FIELDS:
                    val = merged.get(field)
                    if val is not None:
                        setattr(item, field, val)

        elif action == "delete":
            result = await db.execute(
                select(ControlPlanItem).where(
                    ControlPlanItem.item_id == uuid.UUID(item_id_str)
                )
            )
            item = result.scalar_one_or_none()
            if item:
                await db.delete(item)

    # Update CP sync tracking
    cp.sync_pending = keep_partial and accepted_set != offered_ids
    if not cp.sync_pending:
        cp.source_fmea_version_id = fmea_version.version_id
    cp.lock_version = (cp.lock_version or 0) + 1
    cp.updated_by = user_id

    # Create a CP version snapshot
    version = await create_cp_version(
        db,
        cp,
        change_type="fmea_sync",
        change_summary=f"从FMEA版本 v{fmea_version.major_no}.{fmea_version.minor_no} 同步",
        user_id=user_id,
        source_fmea_version_id=fmea_version.version_id,
        commit=False,
    )

    # Audit log
    db.add(AuditLog(
        table_name="control_plans",
        record_id=cp.cp_id,
        action="SYNC_FMEA",
        changed_fields={
            "fmea_version_id": str(fmea_version.version_id),
            "accepted_items": len(accepted_item_ids),
            "new_cp_version": f"v{version.major_no}.{version.minor_no}",
        },
        operated_by=user_id,
    ))

    await db.commit()
    await db.refresh(cp)
    await db.refresh(version)
    return version
