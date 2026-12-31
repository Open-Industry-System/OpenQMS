"""Authorized, scan-gated lifecycle for private agent task attachments.

This service deliberately has no HTTP or multipart knowledge.  A caller reserves
one bounded task/principal slot, stages bounded input, then scans local bytes for safe
metadata or a descriptor-backed download handle.
"""
from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, Final
from uuid import UUID

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.config import settings
from app.core.deps import RequestScope
from app.core.tenant_transaction import TenantBinding
from app.models.agent_task import AgentTask
from app.models.agent_task_attachment import AgentTaskAttachment
from app.models.audit import AuditLog
from app.models.user import User
from app.services.agent_runtime import attachment_budget, attachment_storage, clamav_scan, task_service
from app.services.agent_runtime.attachment_budget import AttachmentCapacityError
from app.services.agent_runtime import control_authority_fence as fence
from app.services.agent_runtime.attachment_scan_queue import scan_turn

_ACTIVE_STATUSES: Final = ("scanning", "promoting", "available")
_RESERVATION_SECONDS: Final = 180
_LOCK_NAMESPACE: Final = 0x415454414348  # "ATTACH" domain separation.
_PREHELD_LOCK_SQL: Final = """
    SELECT EXISTS (SELECT 1 FROM pg_locks
    WHERE locktype='advisory' AND granted AND pid=pg_backend_pid() AND objsubid=1
      AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
      AND classid=((CAST(:key AS bigint) >> 32) & 4294967295)::oid
      AND objid=(CAST(:key AS bigint) & 4294967295)::oid)
"""


class AttachmentTaskStateError(ValueError):
    """The task is not accepting attachment reservations."""


class AttachmentSourceChanged(PermissionError):
    """Current user/tenant/task authority changed before clean promotion."""


class AttachmentInputLimitError(ValueError):
    """The bounded input stream exceeded the fixed attachment limit."""


class AttachmentInputRejected(ValueError):
    """The HTTP boundary rejected multipart metadata after reservation."""


class _ReservationExpired(ValueError):
    pass


@dataclass(frozen=True)
class AttachmentView:
    attachment_id: UUID
    display_name: str | None
    extension: str | None
    byte_size: int | None
    status: str
    created_at: datetime
    updated_at: datetime
    expires_at: datetime


@dataclass
class AttachmentUploadMetadata:
    """Safe display metadata captured by the HTTP boundary, never used as a path."""
    display_name: str | None = None
    extension: str | None = None
    declared_content_type: str | None = None


@dataclass
class ReservedAttachment:
    attachment_id: UUID
    task_id: UUID
    db: AsyncSession
    scope: RequestScope
    binding: TenantBinding | None
    lock_connection: AsyncConnection | None = None
    slot_released: bool = False

    async def __aenter__(self) -> ReservedAttachment:
        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        if not self.slot_released:
            await abandon_upload(self)


@dataclass(frozen=True)
class DownloadHandle:
    """Pins the verified descriptor to its original employee, tenant and target."""
    stream: BinaryIO
    headers: dict[str, str]
    binding: TenantBinding | None
    user_id: UUID
    task_id: UUID
    target: tuple[UUID, UUID]
    attachment_id: UUID
    namespace: attachment_storage.AttachmentNamespace
    sha256: str
    byte_size: int


def _now() -> datetime:
    return datetime.now(UTC)


def _namespace(attachment: AgentTaskAttachment) -> attachment_storage.AttachmentNamespace:
    return attachment_storage.AttachmentNamespace(
        tenant_id=attachment.tenant_id,
        origin_generation=attachment.origin_generation,
        storage_namespace=attachment.storage_namespace,
    )


def _storage() -> attachment_storage.PrivateAttachmentStorage:
    if not settings.AGENT_TASK_ATTACHMENTS_ENABLED or not settings.AGENT_TASK_ATTACHMENT_STORAGE_ROOT:
        raise RuntimeError("attachment storage is unavailable")
    return attachment_storage.PrivateAttachmentStorage(Path(settings.AGENT_TASK_ATTACHMENT_STORAGE_ROOT))


def _lock_key() -> int:
    """Exclude recovery only during promotion, never during scanner I/O."""
    return int.from_bytes(
        hashlib.sha256(_LOCK_NAMESPACE.to_bytes(8, "big")).digest()[:8],
        "big",
        signed=True,
    )


def _storage_lock_key() -> int:
    return int.from_bytes(hashlib.sha256(b"attachment-storage-metadata").digest()[:8], "big", signed=True)


async def _acquire_slot_lock(db: AsyncSession, *, key: int | None = None) -> AsyncConnection:
    key = _lock_key() if key is None else key
    bind = db.bind
    if bind is None or not hasattr(bind, "connect"):
        raise RuntimeError("attachment reservation requires an engine-bound session")
    connection = await bind.connect()
    try:
        # Session advisory locks are reentrant: pooled lock contamination must
        # be discarded instead of treated as a successful fresh acquisition.
        preheld = await connection.scalar(text(_PREHELD_LOCK_SQL), {"key": key})
        if preheld:
            await connection.invalidate()
            raise RuntimeError("attachment pipeline connection was pre-locked")
        held = await connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
        if not held:
            raise AttachmentCapacityError("attachment pipeline is busy")
        await connection.commit()
        return connection
    except BaseException:
        # Any failure after an acquisition is uncertain: only invalidation
        # guarantees a session-level lock cannot return to the pool.
        await connection.invalidate()
        await connection.close()
        raise


async def _release_lock_connection(connection: AsyncConnection, *, key: int | None = None) -> None:
    key = _lock_key() if key is None else key
    try:
        if connection.invalidated:
            return
        if connection.in_transaction():
            await connection.rollback()
        released = await connection.scalar(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
        if not released:
            raise RuntimeError("attachment pipeline lock release failed")
        await connection.rollback()
    except BaseException:
        await connection.invalidate()
        raise
    finally:
        await connection.close()


async def _release_slot_lock(reservation: ReservedAttachment) -> None:
    if reservation.slot_released:
        return
    try:
        if reservation.lock_connection is not None:
            await _release_lock_connection(reservation.lock_connection)
            reservation.lock_connection = None
    finally:
        reservation.slot_released = True


@asynccontextmanager
async def maintenance_pipeline_lock(db: AsyncSession):
    """Exclude staging creation and promotion. Recovery preserves unexpired scanning rows."""
    connection = await _acquire_slot_lock(db)
    try:
        async with _staging_metadata_lock(db):
            yield
    finally:
        await _release_lock_connection(connection)


@asynccontextmanager
async def _staging_metadata_lock(db: AsyncSession):
    # Recovery's snapshot and unreferenced-file sweep must exclude new file
    # creation, while existing nonexpired staging streams remain independent.
    key = _storage_lock_key()
    connection = await _acquire_slot_lock(db, key=key)
    try:
        yield
    finally:
        await _release_lock_connection(connection, key=key)


async def _locked_task(db: AsyncSession, scope: RequestScope, preauthorized: AgentTask) -> AgentTask:
    """Lock only the pre-authorized caller/task row, then reauthorize after waiting."""
    task = await db.scalar(
        select(AgentTask)
        .where(
            AgentTask.task_id == preauthorized.task_id,
            AgentTask.initiator_id == scope.user.user_id,
            AgentTask.executor_user_id == scope.user.user_id,
            AgentTask.target_capa_id == preauthorized.target_capa_id,
            AgentTask.factory_id == preauthorized.factory_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if task is None:
        raise LookupError("Task not found")
    authorized = await task_service.get_task_for_view(db, scope, task.task_id)
    if authorized.task_id != task.task_id:
        raise LookupError("Task not found")
    return task


def _storage_namespace(binding: TenantBinding | None) -> tuple[UUID | None, int | None, str]:
    if binding is None:
        return None, None, "public"
    return binding.tenant_id, binding.generation, f"tenant_{binding.tenant_id.hex}_{binding.generation}"


def _view(attachment: AgentTaskAttachment) -> AttachmentView:
    return AttachmentView(
        attachment_id=attachment.attachment_id,
        display_name=attachment.display_name,
        extension=attachment.extension,
        byte_size=attachment.byte_size,
        status=attachment.status,
        created_at=attachment.created_at,
        updated_at=attachment.updated_at,
        expires_at=(attachment.reservation_expires_at
                    if attachment.status == "scanning" and attachment.reservation_expires_at is not None
                    else attachment.expires_at),
    )


def _audit(db: AsyncSession, attachment: AgentTaskAttachment, actor_id: UUID, action: str, *, status: str) -> None:
    """Record only lifecycle facts; never persist names, bytes, paths or scanner text."""
    db.add(AuditLog(
        table_name="agent_task_attachments",
        record_id=attachment.attachment_id,
        action=action,
        operated_by=actor_id,
        factory_id=attachment.factory_id,
        changed_fields={"status": status},
    ))


async def admit_upload_attempt(db: AsyncSession, scope: RequestScope, task_id: UUID) -> None:
    """Authorize before reading the stream. No DB lock spans multipart input."""
    task = await task_service.get_task_for_view(db, scope, task_id)
    if task.status not in {"ready", "paused"}:
        raise AttachmentTaskStateError("task is not accepting attachments")
    try:
        await attachment_budget.charge_attempt(db, scope.user.user_id)
        # A later parser, storage or scanner failure must not refund an attempt.
        await db.commit()
    except BaseException:
        await db.rollback()
        raise


async def reserve_upload(db: AsyncSession, scope: RequestScope, task_id: UUID) -> ReservedAttachment:
    """Reserve task/principal quota and commit without taking scanner capacity."""
    binding = db.info.get("tenant_binding")
    if binding is not None and not isinstance(binding, TenantBinding):
        raise AttachmentSourceChanged("attachment tenant binding changed")
    preauthorized = await task_service.get_task_for_view(db, scope, task_id)
    try:
        # Serialize this principal's inflight quota across all of their tasks.
        # The row lock lasts only through the reservation commit, never input.
        # Serialize quota writers while allowing audit inserts to take the
        # uploader foreign key's KEY SHARE lock during final task publication.
        user_id = await db.scalar(select(User.user_id).where(User.user_id == scope.user.user_id)
                                  .with_for_update(key_share=True))
        if user_id is None:
            raise AttachmentSourceChanged("attachment uploader changed")
        task = await _locked_task(db, scope, preauthorized)
        if task.status not in {"ready", "paused"}:
            raise AttachmentTaskStateError("task is not accepting attachments")
        now = _now()
        # Serialized by the task lock. Include rejected, expired and purged
        # records; those remain part of the immutable lifecycle history.
        if await db.scalar(select(AgentTaskAttachment.attachment_id).where(
            AgentTaskAttachment.task_id == task_id,
        ).offset(attachment_budget.TASK_HISTORY_LIMIT - 1).limit(1)) is not None:
            raise AttachmentCapacityError("task attachment history full")
        active_count = await db.scalar(
            select(func.count()).select_from(AgentTaskAttachment).where(
                AgentTaskAttachment.task_id == task.task_id,
                or_(
                    AgentTaskAttachment.status.in_(("promoting", "available")),
                    (AgentTaskAttachment.status == "scanning")
                    & or_(
                        AgentTaskAttachment.reservation_expires_at.is_(None),
                        AgentTaskAttachment.reservation_expires_at > now,
                    ),
                ),
            )
        )
        if active_count >= settings.AGENT_TASK_ATTACHMENT_MAX_PER_TASK:
            raise AttachmentCapacityError("attachment capacity reached")
        inflight_count = await db.scalar(select(func.count()).select_from(AgentTaskAttachment).where(
            AgentTaskAttachment.uploaded_by == scope.user.user_id,
            or_(
                AgentTaskAttachment.status == "promoting",
                (AgentTaskAttachment.status == "scanning") & or_(
                    AgentTaskAttachment.reservation_expires_at.is_(None),
                    AgentTaskAttachment.reservation_expires_at > now,
                ),
            ),
        ))
        if inflight_count >= settings.AGENT_TASK_ATTACHMENT_MAX_PER_TASK:
            raise AttachmentCapacityError("attachment uploader inflight capacity reached")
        tenant_id, generation, namespace = _storage_namespace(binding)
        attachment = AgentTaskAttachment(
            task_id=task.task_id,
            factory_id=task.factory_id,
            uploaded_by=scope.user.user_id,
            tenant_id=tenant_id,
            origin_generation=generation,
            storage_namespace=namespace,
            storage_key="pending",
            status="scanning",
            reservation_expires_at=now + timedelta(seconds=_RESERVATION_SECONDS),
            expires_at=now + timedelta(hours=settings.AGENT_TASK_ATTACHMENT_RETENTION_HOURS),
        )
        db.add(attachment)
        await db.flush()
        await attachment_budget.reserve(db, attachment)
        attachment.storage_key = attachment.attachment_id.hex
        _audit(db, attachment, scope.user.user_id, "AGENT_TASK_ATTACHMENT_RESERVED", status="scanning")
        await db.commit()
        return ReservedAttachment(
            attachment_id=attachment.attachment_id,
            task_id=task.task_id,
            db=db,
            scope=scope,
            binding=binding,
        )
    except BaseException:
        await db.rollback()
        raise


async def _transition_failure(reservation: ReservedAttachment, *, status: str, failure_code: str) -> None:
    attachment = await reservation.db.get(AgentTaskAttachment, reservation.attachment_id)
    if attachment is None:
        return
    storage = _storage()
    removed = True
    for area in ("staging", "clean"):
        try:
            storage.remove(_namespace(attachment), attachment.attachment_id, area)
        except OSError:
            removed = False
    if removed:
        await attachment_budget.release(reservation.db, attachment)
    else:
        # Keep the charge until reconciliation has actually removed the file.
        status = "purging"
    attachment.status = status
    attachment.failure_code = failure_code
    attachment.reservation_expires_at = None
    _audit(
        reservation.db,
        attachment,
        reservation.scope.user.user_id,
        "AGENT_TASK_ATTACHMENT_RESULT",
        status=status,
    )
    await reservation.db.commit()
    await reservation.db.refresh(attachment)


async def abandon_upload(reservation: ReservedAttachment) -> None:
    """Release an unconsumed reservation when request setup/body streaming exits."""
    if reservation.slot_released:
        return
    try:
        attachment = await reservation.db.get(AgentTaskAttachment, reservation.attachment_id)
        if attachment is not None and attachment.status in {"scanning", "promoting"}:
            await _transition_failure(reservation, status="failed_storage", failure_code="abandoned")
    finally:
        await _release_slot_lock(reservation)


async def retry_scan(
    db: AsyncSession, scope: RequestScope, task_id: UUID, attachment_id: UUID,
    *, request_deadline: float | None = None,
) -> AttachmentView:
    """Claim one complete quarantined upload. No client bytes or file paths are accepted."""
    await admit_upload_attempt(db, scope, task_id)
    binding = db.info.get("tenant_binding")
    row = await db.scalar(select(AgentTaskAttachment).where(
        AgentTaskAttachment.attachment_id == attachment_id,
        AgentTaskAttachment.task_id == task_id,
        AgentTaskAttachment.uploaded_by == scope.user.user_id,
        AgentTaskAttachment.status == "scanning",
        AgentTaskAttachment.failure_code == "scan_pending",
    ).with_for_update().execution_options(populate_existing=True))
    if (row is None or row.reservation_expires_at is None or row.reservation_expires_at <= _now()
            or (row.tenant_id, row.origin_generation, row.storage_namespace) != _storage_namespace(binding)):
        raise LookupError("pending attachment not found")
    row.failure_code = None
    await db.commit()
    async with ReservedAttachment(attachment_id, task_id, db, scope, binding) as reservation:
        return await receive_and_scan(reservation, None, request_deadline=request_deadline)


async def _defer_scan(
    reservation: ReservedAttachment, size: int, checksum: str, metadata: AttachmentUploadMetadata | None,
) -> AttachmentView:
    """Keep the full quota charge and an immutable deadline across retries."""
    db = reservation.db
    if db.info.get("tenant_binding") != reservation.binding:
        raise AttachmentSourceChanged("attachment tenant binding changed")
    try:
        task = await task_service.get_task_for_view(db, reservation.scope, reservation.task_id)
    except (LookupError, PermissionError) as exc:
        raise AttachmentSourceChanged("attachment source changed") from exc
    if task.status not in {"ready", "paused"}:
        raise AttachmentSourceChanged("task no longer accepts attachments")
    row = await db.get(AgentTaskAttachment, reservation.attachment_id, with_for_update=True, populate_existing=True)
    if (row is None or row.status != "scanning" or row.reservation_expires_at is None
            or row.reservation_expires_at <= _now()):
        raise _ReservationExpired("attachment reservation expired")
    if row.sha256 is None:
        row.reservation_expires_at = min(row.expires_at, _now() + timedelta(minutes=15))
        row.byte_size = size
        row.sha256 = checksum
        if metadata is not None:
            row.display_name = metadata.display_name
            row.extension = metadata.extension
            row.declared_content_type = metadata.declared_content_type
    row.failure_code = "scan_pending"
    await db.commit()
    await db.refresh(row)
    return _view(row)


async def receive_and_scan(
    reservation: ReservedAttachment,
    chunks: AsyncIterator[bytes] | None,
    metadata: AttachmentUploadMetadata | None = None,
    *, request_deadline: float | None = None,
) -> AttachmentView:
    """Write once. A claimed retry may only scan the original verified staging file."""
    db = reservation.db
    storage = _storage()
    file_handle = None
    size = 0
    digest = hashlib.sha256()
    try:
        # Retry already has a durable staging reference. It must not compete
        # for file-creation admission or discard good bytes on a busy lock.
        async with _staging_metadata_lock(db) if chunks is not None else nullcontext():
            attachment = await db.get(AgentTaskAttachment, reservation.attachment_id, populate_existing=True)
            if attachment is None or attachment.status != "scanning":
                raise LookupError("attachment reservation not found")
            deadline = attachment.reservation_expires_at
            if deadline is None or deadline <= _now():
                raise _ReservationExpired("attachment reservation expired")
            if chunks is not None:
                file_handle = storage.create_staging(_namespace(attachment), attachment.attachment_id)
            await db.commit()

        loop = asyncio.get_running_loop()
        expires = loop.time() + (deadline - _now()).total_seconds()
        async with asyncio.timeout_at(expires):
            if chunks is None:
                if attachment.byte_size is None or attachment.sha256 is None:
                    raise ValueError("incomplete staging file")
                size, checksum = attachment.byte_size, attachment.sha256
                file_handle = storage.open_staging(_namespace(attachment), attachment.attachment_id, checksum, size)
            else:
                async for chunk in chunks:
                    if not isinstance(chunk, bytes):
                        raise AttachmentInputLimitError("attachment input must be bytes")
                    size += len(chunk)
                    if size > settings.AGENT_TASK_ATTACHMENT_MAX_BYTES:
                        raise AttachmentInputLimitError("attachment input limit exceeded")
                    file_handle.write(chunk)
                    digest.update(chunk)
                file_handle.flush()
                file_handle.seek(0)
                checksum = digest.hexdigest()
                if metadata is not None and (metadata.display_name is None or metadata.extension is None):
                    raise ValueError("attachment metadata is incomplete")

            # Recovery may have expired this row while the stream was stalled.
            attachment = await db.get(AgentTaskAttachment, reservation.attachment_id, populate_existing=True)
            if (attachment is None or attachment.status != "scanning"
                    or attachment.reservation_expires_at is None or attachment.reservation_expires_at <= _now()):
                raise _ReservationExpired("attachment reservation expired")
            await db.commit()

            async def staged_chunks() -> AsyncIterator[bytes]:
                while chunk := file_handle.read(64 * 1024):
                    yield chunk

            # The HTTP deadline includes body transfer and queueing. Leave
            # time for the full scanner timeout and metadata handoff. Bound
            # pool checkout and quota admission as well as the PG lock wait.
            hard_stop = expires if request_deadline is None else min(expires, request_deadline)
            scan_by = hard_stop - settings.AGENT_TASK_ATTACHMENT_SCAN_TIMEOUT_SECONDS - 5
            if scan_by <= loop.time():
                return await _defer_scan(reservation, size, checksum, metadata)
            admission = asyncio.timeout_at(scan_by)
            try:
                async with admission, scan_turn(db):
                    admission.reschedule(None)
                    scan = await clamav_scan.scan_stream(
                        staged_chunks(),
                        host=settings.AGENT_TASK_ATTACHMENT_CLAMAV_HOST,
                        port=settings.AGENT_TASK_ATTACHMENT_CLAMAV_PORT,
                        timeout_seconds=settings.AGENT_TASK_ATTACHMENT_SCAN_TIMEOUT_SECONDS,
                    )
            except TimeoutError:
                if not admission.expired():
                    raise
                return await _defer_scan(reservation, size, checksum, metadata)
            except clamav_scan.ScannerBusy:
                return await _defer_scan(reservation, size, checksum, metadata)
        file_handle.close()
        file_handle = None
        if scan.failure_code == "scanner_busy":
            return await _defer_scan(reservation, size, checksum, metadata)
        if scan.outcome == "found":
            await _transition_failure(reservation, status="rejected_malware", failure_code="malware_detected")
            attachment = await db.get(AgentTaskAttachment, reservation.attachment_id)
            assert attachment is not None
            return _view(attachment)
        if scan.outcome != "clean":
            await _transition_failure(reservation, status="rejected_scanner", failure_code="scanner_unavailable")
            attachment = await db.get(AgentTaskAttachment, reservation.attachment_id)
            assert attachment is not None
            return _view(attachment)

        # Release the expensive scan turn before competing with maintenance
        # or blocking on any authority, task or publication locks.
        try:
            reservation.lock_connection = await _acquire_slot_lock(db)
        except AttachmentCapacityError:
            return await _defer_scan(reservation, size, checksum, metadata)
        attachment = await db.get(AgentTaskAttachment, reservation.attachment_id, populate_existing=True)
        if (attachment is None or attachment.status != "scanning"
                or attachment.reservation_expires_at is None or attachment.reservation_expires_at <= _now()):
            raise _ReservationExpired("attachment reservation expired")

        # Re-read the current authority and captured binding immediately before
        # the irreversible staging-to-clean promotion.
        if db.info.get("tenant_binding") != reservation.binding:
            raise AttachmentSourceChanged("attachment tenant binding changed")
        try:
            preauthorized = await task_service.get_task_for_view(db, reservation.scope, reservation.task_id)
            task = await _locked_task(db, reservation.scope, preauthorized)
        except (LookupError, PermissionError) as exc:
            raise AttachmentSourceChanged("attachment source changed") from exc
        if task.status not in {"ready", "paused"}:
            raise AttachmentSourceChanged("task no longer accepts attachments")
        attachment = await db.get(AgentTaskAttachment, reservation.attachment_id)
        if attachment is None or attachment.task_id != task.task_id or attachment.status != "scanning":
            raise AttachmentSourceChanged("attachment source changed")
        if metadata is not None:
            attachment.display_name = metadata.display_name
            attachment.extension = metadata.extension
            attachment.declared_content_type = metadata.declared_content_type
        attachment.byte_size = size
        attachment.sha256 = checksum
        attachment.scanner_version = scan.scanner_version
        attachment.scanned_at = _now()
        attachment.reservation_expires_at = None
        attachment.status = "promoting"
        await attachment_budget.settle(db, attachment)
        await db.commit()

        storage.promote(_namespace(attachment), attachment.attachment_id, attachment.sha256, attachment.byte_size)
        # Promotion is a separate durable phase. Re-authorize again afterwards
        # while holding the task row before the only available publication.
        if db.info.get("tenant_binding") != reservation.binding:
            raise AttachmentSourceChanged("attachment tenant binding changed")
        try:
            preauthorized = await task_service.get_task_for_view(db, reservation.scope, reservation.task_id)
            task = await _locked_task(db, reservation.scope, preauthorized)
        except (LookupError, PermissionError) as exc:
            raise AttachmentSourceChanged("attachment source changed") from exc
        attachment = await db.get(AgentTaskAttachment, reservation.attachment_id)
        if (task.status not in {"ready", "paused"} or attachment is None
                or attachment.task_id != task.task_id or attachment.status != "promoting"):
            raise AttachmentSourceChanged("attachment source changed")
        attachment.status = "available"
        _audit(db, attachment, reservation.scope.user.user_id, "AGENT_TASK_ATTACHMENT_RESULT", status="available")
        await db.commit()
        await db.refresh(attachment)
        return _view(attachment)
    except AttachmentCapacityError:
        if file_handle is not None:
            file_handle.close()
        await _transition_failure(reservation, status="failed_storage", failure_code="scanner_busy")
        raise
    except AttachmentSourceChanged:
        if file_handle is not None:
            file_handle.close()
        await _transition_failure(reservation, status="failed_storage", failure_code="source_changed")
        raise
    except asyncio.CancelledError:
        if file_handle is not None:
            file_handle.close()
        await _transition_failure(reservation, status="failed_storage", failure_code="cancelled")
        raise
    except (_ReservationExpired, asyncio.TimeoutError):
        if file_handle is not None:
            file_handle.close()
        await _transition_failure(reservation, status="failed_storage", failure_code="reservation_expired")
        attachment = await db.get(AgentTaskAttachment, reservation.attachment_id)
        assert attachment is not None
        return _view(attachment)
    except AttachmentInputLimitError:
        if file_handle is not None:
            file_handle.close()
        await _transition_failure(reservation, status="failed_storage", failure_code="input_limit")
        raise
    except AttachmentInputRejected:
        if file_handle is not None:
            file_handle.close()
        await _transition_failure(reservation, status="failed_storage", failure_code="input_invalid")
        raise
    except (OSError, ValueError, AttachmentStorageError):
        if file_handle is not None:
            file_handle.close()
        await _transition_failure(reservation, status="failed_storage", failure_code="storage_failed")
        attachment = await db.get(AgentTaskAttachment, reservation.attachment_id)
        assert attachment is not None
        return _view(attachment)
    finally:
        try:
            if file_handle is not None:
                file_handle.close()
        finally:
            await _release_slot_lock(reservation)


# Aliasing the primitive error keeps the narrow exception clause readable while
# preserving the storage module as the only implementation of descriptor safety.
AttachmentStorageError = attachment_storage.AttachmentIntegrityError


async def list_for_view(db: AsyncSession, scope: RequestScope, task_id: UUID) -> list[AttachmentView]:
    task = await task_service.get_task_for_view(db, scope, task_id)
    rows = (await db.scalars(
        select(AgentTaskAttachment)
        .where(
            AgentTaskAttachment.task_id == task.task_id,
            AgentTaskAttachment.expires_at > _now(),
            or_(AgentTaskAttachment.status != "scanning", AgentTaskAttachment.reservation_expires_at > _now()),
        )
        .order_by(AgentTaskAttachment.created_at, AgentTaskAttachment.attachment_id)
    )).all()
    return [_view(row) for row in rows]


async def lock_download(db: AsyncSession, scope: RequestScope, handle: DownloadHandle) -> AgentTaskAttachment:
    """Reverify under transaction locks after hashing and at each bounded send."""
    if db.info.get("tenant_binding") != handle.binding or scope.user.user_id != handle.user_id:
        raise PermissionError("attachment binding changed")
    try:
        task = (await fence.lock_nowait(db, select(AgentTask).where(
            AgentTask.task_id == handle.task_id,
            AgentTask.initiator_id == handle.user_id,
            AgentTask.executor_user_id == handle.user_id,
        ).execution_options(populate_existing=True))).scalar_one_or_none()
        if task is None or (task.target_capa_id, task.factory_id) != handle.target:
            raise LookupError("attachment not found")
        await fence.lock_control_target(db, task)
        await fence.lock_employee_acl(db, (handle.user_id,))
        attachment = (await fence.lock_nowait(db, select(AgentTaskAttachment).where(
            AgentTaskAttachment.task_id == handle.task_id,
            AgentTaskAttachment.attachment_id == handle.attachment_id,
        ).execution_options(populate_existing=True))).scalar_one_or_none()
    except fence.ControlFenceBusy:
        raise PermissionError("attachment unavailable") from None
    # This is the employee's own attachment, independent of a plugin lease.
    await task_service.get_task_for_view(db, scope, handle.task_id)
    if (attachment is None or attachment.status != "available"
            or attachment.expires_at <= _now() or attachment.factory_id != task.factory_id
            or _namespace(attachment) != handle.namespace
            or attachment.tenant_id != (handle.binding.tenant_id if handle.binding else None)
            or (attachment.sha256, attachment.byte_size) != (handle.sha256, handle.byte_size)):
        raise LookupError("attachment not found")
    return attachment


async def open_download(
    db: AsyncSession, scope: RequestScope, task_id: UUID, attachment_id: UUID
) -> DownloadHandle:
    binding = db.info.get("tenant_binding")
    task = await task_service.get_task_for_view(db, scope, task_id)
    target = (task.target_capa_id, task.factory_id)
    attachment = await db.scalar(
        select(AgentTaskAttachment).where(
            AgentTaskAttachment.task_id == task.task_id,
            AgentTaskAttachment.attachment_id == attachment_id,
            AgentTaskAttachment.status == "available",
        ).execution_options(populate_existing=True)
    )
    if attachment is None or attachment.expires_at <= _now() or attachment.sha256 is None or attachment.byte_size is None:
        raise LookupError("attachment not found")
    namespace = _namespace(attachment)
    verified_content = (attachment.sha256, attachment.byte_size)
    try:
        stream = _storage().open_clean(namespace, attachment_id, *verified_content)
    except (OSError, ValueError, attachment_storage.AttachmentIntegrityError) as exc:
        raise LookupError("attachment not found") from exc
    delivered = False
    try:
        handle = DownloadHandle(
            stream=stream, binding=binding, user_id=scope.user.user_id, task_id=task_id,
            target=target, attachment_id=attachment_id, namespace=namespace,
            sha256=verified_content[0], byte_size=verified_content[1],
            headers={
                "Content-Disposition": f'attachment; filename="attachment-{attachment_id}.bin"',
                "Content-Type": "application/octet-stream",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
                "Content-Length": str(verified_content[1]),
            },
        )
        attachment = await lock_download(db, scope, handle)
        try:
            _audit(db, attachment, scope.user.user_id, "AGENT_TASK_ATTACHMENT_DOWNLOAD", status="available")
            await db.commit()
        except BaseException as exc:
            # Do not leave a pending/flushed success audit for a later caller
            # commit after a failed or cancelled handoff.
            try:
                await db.rollback()
            except BaseException:
                exc.add_note("attachment download rollback also failed")
            raise
        delivered = True
        return handle
    finally:
        if not delivered:
            stream.close()


async def purge_for_owner(
    db: AsyncSession, scope: RequestScope, task_id: UUID, attachment_id: UUID
) -> None:
    preauthorized = await task_service.get_task_for_view(db, scope, task_id)
    task = await _locked_task(db, scope, preauthorized)
    attachment = await db.scalar(
        select(AgentTaskAttachment)
        .where(
            AgentTaskAttachment.task_id == task.task_id,
            AgentTaskAttachment.attachment_id == attachment_id,
        )
        .with_for_update()
    )
    if attachment is None or attachment.status != "available":
        raise LookupError("attachment not found")
    attachment.status = "purging"
    await db.commit()
    try:
        _storage().remove(_namespace(attachment), attachment.attachment_id, "clean")
    except OSError:
        await db.rollback()
        raise
    await attachment_budget.release(db, attachment)
    attachment.status = "purged"
    attachment.deleted_at = _now()
    _audit(db, attachment, scope.user.user_id, "AGENT_TASK_ATTACHMENT_DELETE", status="purged")
    await db.commit()
