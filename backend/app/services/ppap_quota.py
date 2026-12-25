"""Transactional quotas for retained PPAP evidence, including drafts and prior revisions."""
import logging
from datetime import timedelta
from uuid import UUID

from sqlalchemy import String, func, select, text, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.supplier import SupplierPPAPElement as Element
from app.models.supplier import SupplierPPAPSubmission as Submission

logger = logging.getLogger(__name__)
MIB = 1024 * 1024
# (retained files, logical bytes). Reserve a fixed share for each registered schema
# rather than reading other tenants' business tables from an upload transaction.
LIMITS = {
    "ppap": (100, 100 * MIB),
    "user": (250, 250 * MIB),
    "factory": (500, 500 * MIB),
    "tenant": (1000, 1000 * MIB),
    "global": (64_000, 64_000 * MIB),
}
USER_HOURLY_UPLOADS = 120
USER_HOURLY_BYTES = 500 * MIB
TENANT_HOURLY_BYTES = 2000 * MIB


def _deny(scope: str) -> None:
    logger.warning("PPAP evidence quota exhausted scope=%s", scope)
    raise ValueError("PPAP 证据存储或上传配额不足，请联系管理员")


async def _check_reservation(db: AsyncSession) -> None:
    # Reserve slot one for single-tenant/public. Include suspended tenants while
    # their records are retained. New tenants never shrink an earlier allocation.
    slot = await db.scalar(text("""
        SELECT CASE WHEN current_schema() = 'public' THEN 1 ELSE (
            SELECT slot FROM (
                SELECT schema_name, 1 + row_number() OVER (ORDER BY created_at, id) AS slot
                FROM public.tenants
            ) ranked WHERE schema_name = current_schema()
        ) END
    """))
    if not slot or any(slot * share > cap for share, cap in zip(LIMITS["tenant"], LIMITS["global"], strict=True)):
        _deny("global")


async def check_evidence_quota(
    db: AsyncSession, parent: Submission, element: Element, user_id: UUID, size: int,
) -> None:
    # All writers for this reserved share serialize until commit. Get a fresh
    # READ COMMITTED snapshot after the lock before inspecting retained usage.
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('ppap-evidence:' || current_schema(), 0))"))
    await _check_reservation(db)

    # Replacements consume write budget too. Pre-accounting uploads are charged
    # at the maximum size for the remainder of their first hour.
    by_user = AuditLog.operated_by == user_id
    written = func.coalesce(AuditLog.changed_fields["bytes"].as_integer(), 10 * MIB)
    operations, user_bytes, tenant_bytes = (await db.execute(select(
        func.count().filter(by_user), func.sum(written).filter(by_user), func.sum(written),
    ).where(
        AuditLog.table_name == "supplier_ppap_elements", AuditLog.action == "UPLOAD_EVIDENCE",
        AuditLog.operated_at >= func.clock_timestamp() - timedelta(hours=1),
    ))).one()
    if (operations >= USER_HOURLY_UPLOADS or (user_bytes or 0) + size > USER_HOURLY_BYTES
            or (tenant_bytes or 0) + size > TENANT_HOURLY_BYTES):
        _deny("hourly")

    # Existing records without private uploader metadata remain charged to
    # the submission creator. New uploads are charged to the actual uploader.
    uploader = func.coalesce(Element.review_data["evidence_uploaded_by"].as_string(), Submission.created_by.cast(String))
    scopes = {
        "ppap": Element.submission_id == parent.submission_id,
        "user": uploader == str(user_id),
        "factory": Submission.factory_id == parent.factory_id,
        "tenant": true(),
    }
    columns = []
    for predicate in scopes.values():
        columns.extend((func.count().filter(predicate), func.sum(func.octet_length(Element.evidence_content)).filter(predicate)))
    # Exclude the locked target, then charge its proposed value exactly once.
    usage = (await db.execute(select(*columns).select_from(Element).join(Submission).where(
        Element.evidence_content.is_not(None), Element.element_id != element.element_id,
    ))).one()
    for index, scope in enumerate(scopes):
        files, used = usage[2 * index:2 * index + 2]
        max_files, max_bytes = LIMITS[scope]
        if files + 1 > max_files or (used or 0) + size > max_bytes:
            _deny(scope)
