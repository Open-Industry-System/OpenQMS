import uuid

import pytest

from app.graph.jsonb_repository import JSONBRepository
from app.models.fmea import FMEADocument
from app.models.product_line import ProductLine


@pytest.fixture
async def search_lines(db, default_factory, admin_user):
    lines = [
        ProductLine(code=uuid.uuid4().hex[:10], name=name, factory_id=default_factory.id)
        for name in ("装配", "检验")
    ]
    db.add_all(lines)
    await db.flush()
    for line, status, names in [
        (lines[0], "draft", ["密封外圈", "接头%_A", "İSTANBUL", "ΟΣ", "bcdabc"]),
        (lines[0], "approved", ["abcdab", "cdabcd", "abd"]),
        (lines[1], "approved", ["密封外圈", "bcdabc"]),
    ]:
        nodes = [{"id": str(i), "type": "FailureMode", "name": name} for i, name in enumerate(names)]
        nodes.append({"id": "c", "type": "FailureCause", "name": "密封外圈"})
        db.add(FMEADocument(
            fmea_id=uuid.uuid4(), document_no="T-" + uuid.uuid4().hex[:10],
            title="图谱搜索", fmea_type="PFMEA", product_line_code=line.code,
            factory_id=default_factory.id, created_by=admin_user.user_id, status=status,
            graph_data={"nodes": nodes, "edges": []},
        ))
    await db.flush()
    return [line.code for line in lines]


@pytest.mark.asyncio
async def test_keyword_includes_drafts_and_matches_literal_lowercase(db, search_lines):
    repo = JSONBRepository(db)
    for keyword, expected in [
        ("密封", "密封外圈"), ("%_a", "接头%_A"), ("ος", "ΟΣ"), ("\u0307", "İSTANBUL"),
    ]:
        result = await repo.find_similar_nodes("FailureMode", keyword, search_lines[0])
        assert [row["name"] for row in result] == [expected]


@pytest.mark.asyncio
async def test_similar_scores_all_approved_candidates_in_scope_before_limit(db, search_lines):
    search = JSONBRepository(db).find_similar_nodes_advanced
    assert await search("FailureMode", "abcdab", []) == []
    best, = await search("FailureMode", "abcdab", search_lines[:1], limit=1)
    assert (best["name"], best["similarity_score"], best["match_reason"]) == ("cdabcd", 1.0, "text_similarity")
    assert (best["product_line_code"], best["product_line_name"]) == (search_lines[0], "装配")
    matches = await search("FailureMode", "abcdab", search_lines, min_similarity=0.9)
    assert {row["name"] for row in matches} == {"cdabcd", "bcdabc"}
    assert len(matches) == 2
    # 1/3 超过阈值，展示时才舍入到 0.333。
    matches = await search("FailureMode", "abc", search_lines[:1], min_similarity=0.3333)
    assert ("abd", 0.333) in [(row["name"], row["similarity_score"]) for row in matches]


@pytest.mark.asyncio
async def test_neo4j_scores_bounded_candidates_without_blocking_loop(monkeypatch):
    import threading
    from unittest.mock import AsyncMock, MagicMock

    from app.graph import similarity
    from app.graph.neo4j_repository import Neo4jRepository

    loop_thread = threading.get_ident()
    normalized = []
    original = similarity.SimilarityQuery

    def prepare(query):
        assert threading.get_ident() != loop_thread
        normalized.append(query)
        return original(query)

    monkeypatch.setattr(similarity, "SimilarityQuery", prepare)
    driver = MagicMock()
    session = driver.session.return_value.__aenter__.return_value
    session.run = AsyncMock()
    session.run.return_value.data.return_value = [
        {"name": "abc", "node_id": "1"}, {"name": "cdabcd", "node_id": "2"},
    ]
    repo = Neo4jRepository(driver)
    best, = await repo.find_similar_nodes_advanced("FailureMode", "abcdab", None, limit=1)
    assert best["node_id"] == "2" and best["similarity_score"] == 1
    assert normalized == ["abcdab"]
    assert "LIMIT $candidate_limit" in session.run.await_args.args[0]
    assert session.run.await_args.kwargs["candidate_limit"] == similarity.MAX_CANDIDATES + 1


@pytest.mark.asyncio
async def test_no_partial_rank_when_scope_exceeds_cap(db, search_lines, monkeypatch):
    from fastapi import HTTPException
    from app.graph import similarity, jsonb_repository

    monkeypatch.setattr(similarity, "MAX_CANDIDATES", 2)
    monkeypatch.setattr(jsonb_repository, "MAX_CANDIDATES", 2)
    with pytest.raises(HTTPException) as error:
        await JSONBRepository(db).find_similar_nodes_advanced("FailureMode", "abcdab", search_lines, limit=1)
    assert error.value.status_code == 422


@pytest.mark.asyncio
async def test_graph_rate_and_concurrency_cross_transactions(db, monkeypatch):
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

    from app.graph import similarity

    original = similarity.login_key
    prefix = str(uuid.uuid4())
    monkeypatch.setattr(similarity, "login_key", lambda key: original(prefix + key))
    monkeypatch.setattr(similarity, "USER_RATE", 1)
    monkeypatch.setattr(similarity, "TENANT_RATE", 2)
    engine = db.bind.engine if isinstance(db.bind, AsyncConnection) else db.bind
    user = uuid.uuid4()
    async with AsyncSession(engine) as first, AsyncSession(engine) as second, AsyncSession(engine) as third:
        async with similarity.graph_slot(first, user):
            with pytest.raises(HTTPException) as concurrent:
                async with similarity.graph_slot(second, user):
                    pytest.fail("admitted duplicate user")
            assert concurrent.value.status_code == 429
            async with similarity.graph_slot(second, uuid.uuid4()):
                with pytest.raises(HTTPException) as tenant:
                    async with similarity.graph_slot(third, uuid.uuid4()):
                        pytest.fail("admitted third tenant request")
                assert tenant.value.status_code == 429
    for principal in [user, uuid.uuid4()]:
        async with AsyncSession(engine) as request:
            with pytest.raises(HTTPException) as rate:
                async with similarity.graph_slot(request, principal):
                    pytest.fail("refunded a rolled-back search")
            assert rate.value.headers["Retry-After"] == "60"


@pytest.mark.parametrize("keyword", ["ZZZ", "a", "密封", "\u0307"])
async def test_legacy_keyword_caps_candidates_before_filter_and_limit(db, search_lines, keyword, monkeypatch):
    from fastapi import HTTPException
    from app.graph import jsonb_repository

    monkeypatch.setattr(jsonb_repository, "MAX_CANDIDATES", 7)
    with pytest.raises(HTTPException) as exc:
        await JSONBRepository(db).find_similar_nodes("FailureMode", keyword, search_lines[0], limit=1)
    assert exc.value.status_code == 422
    monkeypatch.setattr(jsonb_repository, "MAX_CANDIDATES", 8)
    rows = await JSONBRepository(db).find_similar_nodes("FailureMode", keyword, search_lines[0], limit=1)
    assert len(rows) == int(keyword != "ZZZ")


@pytest.mark.parametrize(("setting", "actual"), [
    ("MAX_STATS_DOCUMENTS", 2), ("MAX_STATS_NODES", 10), ("MAX_STATS_MODES", 8),
])
async def test_stats_reject_overflow_before_risk_computation(db, search_lines, monkeypatch, setting, actual):
    from fastapi import HTTPException
    from app.graph import jsonb_repository

    repo = JSONBRepository(db)
    monkeypatch.setattr(jsonb_repository, setting, actual)
    assert (await repo.get_cross_fmea_stats(search_lines[0]))["total_nodes"] == 10
    monkeypatch.setattr(jsonb_repository, setting, actual - 1)
    monkeypatch.setattr(repo, "_aggregate_stats", lambda _: pytest.fail("partial graph passed to risk computation"))
    with pytest.raises(HTTPException) as exc:
        await repo.get_cross_fmea_stats(search_lines[0])
    assert exc.value.status_code == 422


async def test_scoped_reads_bound_graph_bytes_and_preserve_shorter_timeouts(db, search_lines, monkeypatch):
    from fastapi import HTTPException
    from sqlalchemy import text
    from app.graph import jsonb_repository

    repo = JSONBRepository(db)
    await db.execute(text("SET LOCAL statement_timeout = '0'"))
    await repo.find_similar_nodes("FailureMode", "ab", search_lines[0])
    assert await db.scalar(text("SHOW statement_timeout")) == "5s"
    await db.execute(text("SET LOCAL statement_timeout = '2s'"))
    monkeypatch.setattr(jsonb_repository, "MAX_STATS_BYTES", 128)
    with pytest.raises(HTTPException) as exc:
        await repo.get_global_stats([search_lines[0]])
    assert exc.value.status_code == 422
    assert await db.scalar(text("SHOW statement_timeout")) == "2s"


@pytest.mark.parametrize("column", ["documents", "nodes", "modes", "edges", "updated_modes"])
async def test_projection_stats_budget_rejection(column, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from fastapi import HTTPException
    from app.graph import neo4j_repository as neo

    driver = MagicMock()
    session = driver.session.return_value.__aenter__.return_value
    for cap in ["MAX_STATS_DOCUMENTS", "MAX_STATS_NODES", "MAX_STATS_MODES", "MAX_STATS_EDGES"]:
        monkeypatch.setattr(neo, cap, 2 if cap == "MAX_STATS_NODES" else 1)

    results = [
        [{"cnt": 2 if column == "documents" else 1}],
        [{"type": "FailureMode", "cnt": {"nodes": 3, "modes": 2}.get(column, 1),
          "edges": 2 if column == "edges" else 1}],
        [{}, {}],  # Projection grew between preflight and mode read.
    ]
    session.run = AsyncMock(side_effect=[AsyncMock(data=AsyncMock(return_value=v)) for v in results])
    with pytest.raises(HTTPException) as exc:
        await neo.Neo4jRepository(driver).get_cross_fmea_stats("line")
    assert exc.value.status_code == 422
    assert session.run.await_count == {"documents": 1, "updated_modes": 3}.get(column, 2)
    for call, key, expected in zip(session.run.await_args_list, ("doc_limit", "node_limit", "mode_limit"), (2, 3, 2)):
        assert 0 < call.args[0].timeout <= 5
        assert f"LIMIT ${key}" in str(call.args[0]) and call.kwargs[key] == expected


async def test_projection_keyword_overflow_rejects_nonmatches(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from fastapi import HTTPException
    from app.graph import neo4j_repository as neo

    driver = MagicMock()
    session = driver.session.return_value.__aenter__.return_value
    session.run = AsyncMock()
    session.run.return_value.data.return_value = [{"matched": False}, {"matched": False}]
    monkeypatch.setattr(neo, "MAX_CANDIDATES", 1)
    with pytest.raises(HTTPException) as exc:
        await neo.Neo4jRepository(driver).find_similar_nodes("FailureMode", "missing", "line", 1)
    assert exc.value.status_code == 422
    call = session.run.await_args
    assert 0 < call.args[0].timeout <= 5
    assert call.kwargs["candidate_limit"] == 2
    assert str(call.args[0]).index("LIMIT $candidate_limit") < str(call.args[0]).index("CONTAINS")
