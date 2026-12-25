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


def test_neo4j_repo_has_find_similar_nodes_advanced():
    """验证 Neo4jRepository 已实现 find_similar_nodes_advanced。"""
    from app.graph.neo4j_repository import Neo4jRepository
    assert hasattr(Neo4jRepository, "find_similar_nodes_advanced")
    import inspect
    assert "compute_similarity" in inspect.getsource(Neo4jRepository.find_similar_nodes_advanced)
