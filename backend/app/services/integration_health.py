from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.erp import ERPConnection, ERPSyncJob
from app.models.mes import MESConnection, MESSyncJob
from app.models.plm import PLMConnection, PLMSyncJob
from app.schemas.integration_health import ConnectionHealth


def _safe_failure_reason(message: str | None):
    # Sync workers persist exception text, which can include credentials or URLs.
    text = (message or "").casefold()
    if any(value in text for value in ("超时", "timed out", "timeout", "time out")):
        return "timeout"
    if any(value in text for value in ("401 unauthorized", "403 forbidden", "'401 ", "'403 ")):
        return "credentials"
    if any(value in text for value in ("connection refused", "connecterror", "connection attempts failed")):
        return "unreachable"
    return "check_sync"


async def read_connection_health(
    db: AsyncSession,
    connections: Sequence[ERPConnection | MESConnection | PLMConnection],
    job: type[ERPSyncJob] | type[MESSyncJob] | type[PLMSyncJob],
) -> dict[UUID, ConnectionHealth]:
    """Read the latest stored outcome per data type for the scoped connection page."""
    targets = [(connection.connection_id, connection.factory_id) for connection in connections]
    if not targets:
        return {}

    health = {connection_id: ConnectionHealth(status="unverified") for connection_id, _ in targets}
    query = select(job.connection_id, job.status, job.completed_at, job.consecutive_failures, job.error_message).where(
        tuple_(job.connection_id, job.factory_id).in_(targets),
        job.status != "cancelled",
    ).order_by(func.greatest(job.started_at, job.completed_at).desc().nulls_last(), job.job_id)

    for connection_id, status, completed_at, failures, error in await db.execute(query):
        previous = health[connection_id].status
        if previous == "failed":
            continue
        if status == "failed" or failures > 0:
            health[connection_id] = ConnectionHealth(status="failed", failure_reason=_safe_failure_reason(error))
        elif previous == "unverified" and (status == "completed" or completed_at is not None):
            health[connection_id] = ConnectionHealth(status="healthy")
    return health
