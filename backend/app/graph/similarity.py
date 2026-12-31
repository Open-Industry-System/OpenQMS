"""Shared admission and limits for graph readers."""
import asyncio
import time
from contextlib import asynccontextmanager

import anyio
from fastapi import HTTPException
from neo4j.exceptions import Neo4jError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncConnection

from app.services.platform_login_limiter import login_key
from app.utils.similarity import SimilarityQuery

MAX_QUERY = 256
MAX_CANDIDATES = 2000
MAX_NAME = 1024
MAX_SCORING_CHARS = 512_000
QUERY_SECONDS = 5
USER_RATE = 20
TENANT_RATE = 100

_CHARGE = text("""
    INSERT INTO public.platform_login_attempts AS a (key_kind, key_hash, attempts, expires_at)
    VALUES ('graph-min', :key, 1, statement_timestamp() + interval '1 minute')
    ON CONFLICT (key_kind, key_hash) DO UPDATE SET
        attempts = CASE WHEN a.expires_at <= statement_timestamp() THEN 1 ELSE a.attempts + 1 END,
        expires_at = CASE WHEN a.expires_at <= statement_timestamp() THEN excluded.expires_at ELSE a.expires_at END
    WHERE a.expires_at <= statement_timestamp() OR a.attempts < :cap
    RETURNING attempts
""")


async def limit_statement(db):
    # A local setting expires with this transaction. Preserve any stricter
    # timeout configured by the operator, including a per-role deadline.
    await db.execute(text("""
        SELECT set_config('statement_timeout', :timeout, true)
        FROM pg_catalog.pg_settings
        WHERE name = 'statement_timeout' AND (setting::int = 0 OR setting::int > :ms)
    """), {"timeout": f"{QUERY_SECONDS}s", "ms": int(QUERY_SECONDS * 1000)})


def too_broad():
    return HTTPException(422, "相似节点查询范围过大，请缩小查询范围或精简节点名称")


def busy(seconds=5):
    return HTTPException(429, "图查询繁忙，请稍后重试", headers={"Retry-After": str(seconds)})


@asynccontextmanager
async def graph_slot(db, user_id):
    binding = db.info.get("tenant_binding")
    tenant = binding.tenant_id if binding else "single"
    owners = [(f"user/{tenant}/{user_id}", 1, USER_RATE), (f"tenant/{tenant}", 2, TENANT_RATE)]
    engine = db.bind.engine if isinstance(db.bind, AsyncConnection) else db.bind
    try:
        async with asyncio.timeout(2):
            # Locks live until the read transaction ends. Charge both fixed windows
            # independently so cancelling a costly query cannot refund its rate.
            for owner, slots, _ in owners:
                for i in range(slots):
                    if await db.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
                                       {"key": f"graph-similar/{owner}/{i}"}):
                        break
                else:
                    raise busy()
            async with engine.begin() as counter:
                for owner, _, cap in owners:
                    if await counter.scalar(_CHARGE, {"key": login_key(owner), "cap": cap}) is None:
                        raise busy(60)
    except (TimeoutError, PoolTimeout):
        raise busy() from None
    try:
        async with asyncio.timeout(QUERY_SECONDS):
            yield
    except (TimeoutError, DBAPIError, Neo4jError) as exc:
        if isinstance(exc, DBAPIError) and getattr(exc.orig, "sqlstate", None) != "57014":
            raise
        if isinstance(exc, Neo4jError) and "timedout" not in (exc.code or "").lower():
            raise
        raise HTTPException(503, "图查询超时，请缩小查询范围", headers={"Retry-After": "5"}) from None


def _rank(rows, query_text, limit, threshold, deadline):
    if len(rows) > MAX_CANDIDATES or len(query_text) > MAX_QUERY:
        raise too_broad()
    scorer = SimilarityQuery(query_text)
    remaining = MAX_SCORING_CHARS
    matches = []
    for row in rows:
        if time.monotonic() >= deadline:
            raise HTTPException(503, "图查询评分超时")
        name = row["name"] or ""
        remaining -= len(name)
        if remaining < 0 or len(name) > MAX_NAME or len(row["node_id"] or "") > 256:
            raise too_broad()
        score, reason = scorer.score(name)
        if score >= threshold:
            matches.append({**row, "similarity_score": round(score, 3), "match_reason": reason})
    matches.sort(key=lambda row: row["similarity_score"], reverse=True)
    return matches[:limit]


async def rank_candidates(rows, query_text, limit, min_similarity):
    return await anyio.to_thread.run_sync(
        _rank, rows, query_text, limit, min_similarity, time.monotonic() + 2,
    )
