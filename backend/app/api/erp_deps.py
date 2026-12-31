"""Dedicated API key authentication for ERP ingestion."""
from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.erp import ERPConnection
from app.services.ingest_auth import authenticate


async def require_erp_api_key(request: Request, db: AsyncSession = Depends(get_db)) -> ERPConnection:
    return await authenticate(request, db, ERPConnection)
