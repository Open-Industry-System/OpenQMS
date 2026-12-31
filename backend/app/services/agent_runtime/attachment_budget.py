"""Retention admission. The caller owns every transaction and the file lifecycle."""
from pathlib import Path
from shutil import disk_usage
from uuid import UUID

from sqlalchemy import case, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.agent_task_attachment import AgentTaskAttachment as File
from app.services.platform_login_limiter import login_key

MIB = 1024 * 1024
# Limits are independent of the per-task and in-flight limits.
USER_LIMIT = (25, 250 * MIB)
TENANT_LIMIT = (250, 2048 * MIB)
DEPLOYMENT_LIMIT = (2000, 8192 * MIB)
MIN_FREE = 128 * MIB
# File quotas are released after unlink. Attempts and historical metadata
# must stay bounded even when every upload fails or is immediately deleted.
TASK_HISTORY_LIMIT = 128
USER_ATTEMPTS_PER_HOUR = 60
TENANT_ATTEMPTS_PER_HOUR = 600
DEPLOYMENT_ATTEMPTS_PER_HOUR = 2400
RETAINED = ("scanning", "promoting", "available", "purging")


class AttachmentCapacityError(ValueError):
    """No upload capacity. Do not expose other tenants' usage."""


class AttachmentAttemptLimit(AttachmentCapacityError):
    """The caller must wait before starting another upload."""


_CHARGE = text("""
    INSERT INTO public.platform_login_attempts AS a (key_kind, key_hash, attempts, expires_at)
    VALUES ('task-file', :key, 1, statement_timestamp() + interval '1 hour')
    ON CONFLICT (key_kind, key_hash) DO UPDATE SET
        attempts = CASE WHEN a.expires_at <= statement_timestamp() THEN 1 ELSE a.attempts + 1 END,
        expires_at = CASE WHEN a.expires_at <= statement_timestamp()
            THEN excluded.expires_at ELSE a.expires_at END
    WHERE a.expires_at <= statement_timestamp() OR a.attempts < :cap
    RETURNING attempts
""")


async def charge_attempt(db: AsyncSession, user_id: UUID) -> None:
    """Use fixed server-derived keys, never task IDs or client metadata."""
    binding = db.info.get("tenant_binding")
    tenant = binding.tenant_id if binding else "single"
    for key, cap in (
        (f"user/{tenant}/{user_id}", USER_ATTEMPTS_PER_HOUR),
        (f"tenant/{tenant}", TENANT_ATTEMPTS_PER_HOUR),
        ("deployment", DEPLOYMENT_ATTEMPTS_PER_HOUR),
    ):
        if await db.scalar(_CHARGE, {"key": login_key(key), "cap": cap}) is None:
            raise AttachmentAttemptLimit("attachment attempt limit reached")


def _check(files, used, limit, requested):
    if files >= limit[0] or (used or 0) + requested > limit[1]:
        raise AttachmentCapacityError("attachment capacity reached")


def _key(row: File) -> dict:
    return {"ns": row.storage_namespace, "id": row.attachment_id}


async def reserve(db: AsyncSession, row: File) -> None:
    """Call after flushing the new row, before commit or staging file creation."""
    requested = settings.AGENT_TASK_ATTACHMENT_MAX_BYTES
    # READ COMMITTED takes a fresh snapshot *after* the previous writer commits.
    # Serialize only admissions, never network reads, scanning or file deletion.
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('agent-attachment-retained', 0))"))
    size = case((File.status == "scanning", 20 * MIB), else_=func.coalesce(File.byte_size, 20 * MIB))
    owned = File.uploaded_by == row.uploaded_by
    # The tenant-local table spans task IDs and previous storage generations.
    # Expiry by itself never frees bytes. Physical removal must finish first.
    totals = (await db.execute(select(
        func.count().filter(owned), func.sum(size).filter(owned), func.count(), func.sum(size),
    ).where(File.status.in_(RETAINED), File.attachment_id != row.attachment_id))).one()
    _check(*totals[:2], USER_LIMIT, requested)
    _check(*totals[2:], TENANT_LIMIT, requested)
    count, used, pending = (await db.execute(text("""
        SELECT count(*), sum(reserved_bytes), sum(reserved_bytes) FILTER (WHERE pending)
        FROM public.agent_attachment_retained
    """))).one()
    _check(count, used, DEPLOYMENT_LIMIT, requested)
    root = Path(settings.AGENT_TASK_ATTACHMENT_STORAGE_ROOT)
    try:
        if disk_usage(root if root.exists() else root.parent).free < MIN_FREE + requested + (pending or 0):
            raise AttachmentCapacityError("attachment disk capacity reached")
    except OSError as exc:
        raise AttachmentCapacityError("attachment storage unavailable") from exc

    await db.execute(text("""
        INSERT INTO public.agent_attachment_retained (storage_namespace, attachment_id, reserved_bytes, pending)
        VALUES (:ns, :id, :size, true)
    """), {**_key(row), "size": requested})


async def settle(db: AsyncSession, row: File) -> None:
    """Replace the reservation with the verified size in the promotion commit."""
    result = await db.execute(text("""
        UPDATE public.agent_attachment_retained SET reserved_bytes = :size, pending = false
        WHERE storage_namespace = :ns AND attachment_id = :id AND reserved_bytes >= :size
        RETURNING attachment_id
    """), {**_key(row), "size": row.byte_size})
    if result.scalar_one_or_none() is None:
        raise AttachmentCapacityError("missing or insufficient attachment reservation")


async def release(db: AsyncSession, row: File) -> None:
    """Idempotent on recovery, only after the bytes have been removed."""
    await db.execute(text("""
        DELETE FROM public.agent_attachment_retained WHERE storage_namespace = :ns AND attachment_id = :id
    """), _key(row))
