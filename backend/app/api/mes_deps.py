"""Dedicated API key authentication for MES ingestion."""
from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.mes import MESConnection
from app.services.ingest_auth import authenticate


async def require_mes_api_key(request: Request, db: AsyncSession = Depends(get_db)) -> MESConnection:
    return await authenticate(request, db, MESConnection)
