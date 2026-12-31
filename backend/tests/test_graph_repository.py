import types
import pytest
from unittest.mock import AsyncMock, MagicMock
from app.graph.jsonb_repository import JSONBRepository
from app.state_machines.fmea_state import compute_ap


def test_compute_ap_consistency_with_frontend_matrix():
    """验证 compute_ap 与前端 AIAG-VDA 矩阵一致。"""
    assert compute_ap(10, 10, 10) == "H"
    assert compute_ap(1, 1, 1) == "L"
    assert compute_ap(9, 3, 7) == "H"
    assert compute_ap(9, 3, 5) == "M"
    assert compute_ap(9, 3, 4) == "L"
    assert compute_ap(7, 6, 2) == "H"
    assert compute_ap(7, 6, 1) == "M"
    assert compute_ap(4, 8, 5) == "H"
    assert compute_ap(4, 8, 4) == "M"
    assert compute_ap(3, 8, 5) == "M"
    assert compute_ap(3, 8, 4) == "L"


def _make_mock_fmea(**kwargs):
    """用 SimpleNamespace 构建稳定的 mock FMEA 对象，避免 AsyncMock 属性漂移。"""
    return types.SimpleNamespace(**kwargs)


@pytest.mark.asyncio
async def test_jsonb_repository_stats_field_structure():
    """验证 JSONBRepository stats 返回字段结构完整且 ap_distribution 含全键。"""
    mock_fmea = _make_mock_fmea(
        fmea_id="test-fmea-id",
        document_no="PFMEA-2026-001",
        graph_data={
            "nodes": [
                {"id": "n1", "type": "FailureMode", "name": "焊接不良"},
                {"id": "n2", "type": "FailureMode", "name": "虚焊"},
                {"id": "n3", "type": "Function", "name": "导电功能"},
                {"id": "e1", "type": "FailureEffect", "name": "开裂", "severity": 9},
                {"id": "e2", "type": "FailureEffect", "name": "断裂", "severity": 7},
                {"id": "c1", "type": "FailureCause", "name": "温度高", "occurrence": 8},
                {"id": "c2", "type": "FailureCause", "name": "压力不足", "occurrence": 4},
                {"id": "d1", "type": "DetectionControl", "name": "目检", "detection": 5},
                {"id": "d2", "type": "DetectionControl", "name": "X光", "detection": 3},
            ],
            "edges": [
                {"source": "n1", "target": "e1", "type": "EFFECT_OF"},
                {"source": "n2", "target": "e2", "type": "EFFECT_OF"},
                {"source": "c1", "target": "n1", "type": "CAUSE_OF"},
                {"source": "c2", "target": "n2", "type": "CAUSE_OF"},
                {"source": "c1", "target": "d1", "type": "DETECTED_BY"},
                {"source": "c2", "target": "d2", "type": "DETECTED_BY"},
            ],
        },
    )

    # SQLAlchemy result.scalars().all() 是同步链，用 MagicMock
    result_mock = MagicMock()
    result_mock.scalars.return_value.all.return_value = [mock_fmea]

    mock_db = AsyncMock()
    mock_db.execute.return_value = result_mock

    repo = JSONBRepository(mock_db)
    data = await repo.get_cross_fmea_stats("DC-DC-100")

    assert "total_fmeas" in data
    assert "total_nodes" in data
    assert "node_type_distribution" in data
    assert "ap_distribution" in data
    assert "high_ap_nodes" in data
    assert "avg_rpn" in data
    assert "top_failure_modes" in data

    # ap_distribution 必须含全键
    ap = data["ap_distribution"]
    assert ap == {"H": 1, "M": 1, "L": 0}  # n1=H, n2=M

    # high_ap_nodes 按 RPN 降序
    rpns = [n["rpn"] for n in data["high_ap_nodes"]]
    assert rpns == sorted(rpns, reverse=True)

    # top_failure_modes 含 document_no
    assert data["top_failure_modes"][0]["document_no"] == "PFMEA-2026-001"


@pytest.mark.asyncio
async def test_jsonb_repository_stats_empty_sod_handling():
    """验证空 S/O/D 时跳过 AP 计算、RPN=0。"""
    mock_fmea = _make_mock_fmea(
        fmea_id="test-fmea-id",
        document_no="PFMEA-2026-001",
        graph_data={
            "nodes": [
                {"id": "n1", "type": "FailureMode", "name": "无数据", "severity": 0, "occurrence": 0, "detection": 0},
            ],
            "edges": []
        },
    )

    result_mock = MagicMock()
    result_mock.scalars.return_value.all.return_value = [mock_fmea]

    mock_db = AsyncMock()
    mock_db.execute.return_value = result_mock

    repo = JSONBRepository(mock_db)
    data = await repo.get_cross_fmea_stats("DC-DC-100")

    assert data["ap_distribution"] == {"H": 0, "M": 0, "L": 0}
    assert data["avg_rpn"] == 0
    assert data["high_ap_nodes"] == []


import uuid as _uuid


def _mock_fmea_global(document_no, product_line_code, graph_data):
    """构造 mock FMEADocument（复用现有文件中的 _make_mock_fmea 风格）。"""
    return types.SimpleNamespace(
        fmea_id=_uuid.uuid4(),
        document_no=document_no,
        product_line_code=product_line_code,
        graph_data=graph_data,
    )


@pytest.mark.asyncio
async def test_jsonb_get_cross_fmea_stats_top_failure_modes_has_document_no():
    """验证 JSONB get_cross_fmea_stats 的 top_failure_modes 包含 document_no。"""
    mock_db = AsyncMock()
    result_mock = MagicMock()

    # 图数据必须包含 DetectionControl + DETECTED_BY，否则 D=0 → RPN=0
    fmea = _mock_fmea_global(
        document_no="PFMEA-2026-001",
        product_line_code="DC-DC-100",
        graph_data={
            "nodes": [
                {"id": "fm1", "type": "FailureMode", "name": "焊接不良"},
                {"id": "e1", "type": "FailureEffect", "name": "开裂", "severity": 8},
                {"id": "c1", "type": "FailureCause", "name": "温度高", "occurrence": 5},
                {"id": "d1", "type": "DetectionControl", "name": "目检", "detection": 4},
            ],
            "edges": [
                {"source": "fm1", "target": "e1", "type": "EFFECT_OF"},
                {"source": "c1", "target": "fm1", "type": "CAUSE_OF"},
                {"source": "c1", "target": "d1", "type": "DETECTED_BY"},
            ],
        },
    )

    result_mock.scalars.return_value.all.return_value = [fmea]
    mock_db.execute.return_value = result_mock

    repo = JSONBRepository(mock_db)
    stats = await repo.get_cross_fmea_stats("DC-DC-100")

    assert "top_failure_modes" in stats
    assert len(stats["top_failure_modes"]) == 1
    assert stats["top_failure_modes"][0]["document_no"] == "PFMEA-2026-001"


@pytest.mark.asyncio
async def test_jsonb_get_global_stats_aggregates_all_product_lines():
    """验证 JSONB get_global_stats 聚合所有产品线，不限制 product_line_code。"""
    mock_db = AsyncMock()
    result_mock = MagicMock()

    fmea_a = _mock_fmea_global(
        document_no="PFMEA-2026-001",
        product_line_code="DC-DC-100",
        graph_data={
            "nodes": [
                {"id": "fm1", "type": "FailureMode", "name": "焊接不良"},
                {"id": "e1", "type": "FailureEffect", "name": "开裂", "severity": 8},
                {"id": "c1", "type": "FailureCause", "name": "温度高", "occurrence": 5},
                {"id": "d1", "type": "DetectionControl", "name": "目检", "detection": 4},
            ],
            "edges": [
                {"source": "fm1", "target": "e1", "type": "EFFECT_OF"},
                {"source": "c1", "target": "fm1", "type": "CAUSE_OF"},
                {"source": "c1", "target": "d1", "type": "DETECTED_BY"},
            ],
        },
    )
    fmea_b = _mock_fmea_global(
        document_no="PFMEA-2026-002",
        product_line_code="DC-DC-200",
        graph_data={
            "nodes": [
                {"id": "fm2", "type": "FailureMode", "name": "密封失效"},
                {"id": "e2", "type": "FailureEffect", "name": "漏水", "severity": 7},
                {"id": "c2", "type": "FailureCause", "name": "老化", "occurrence": 4},
                {"id": "d2", "type": "DetectionControl", "name": "气密测试", "detection": 3},
            ],
            "edges": [
                {"source": "fm2", "target": "e2", "type": "EFFECT_OF"},
                {"source": "c2", "target": "fm2", "type": "CAUSE_OF"},
                {"source": "c2", "target": "d2", "type": "DETECTED_BY"},
            ],
        },
    )

    result_mock.scalars.return_value.all.return_value = [fmea_a, fmea_b]
    mock_db.execute.return_value = result_mock

    repo = JSONBRepository(mock_db)
    stats = await repo.get_global_stats()

    # 聚合两个产品线的全部文档
    assert stats["total_fmeas"] == 2
    # 两个 FMEA 的 FailureMode 都因 RPN>0 进入 top_failure_modes
    assert len(stats["top_failure_modes"]) == 2
    # 验证两份文档的 document_no 都在结果中
    doc_nos = {tm["document_no"] for tm in stats["top_failure_modes"]}
    assert doc_nos == {"PFMEA-2026-001", "PFMEA-2026-002"}
    # top_failure_modes 均包含 document_no（Task 1 修复）
    for tm in stats["top_failure_modes"]:
        assert "document_no" in tm


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(("kind", "s", "rpn", "ap"), [
    ("PFMEA", 9, 270, "H"),
    ("DFMEA", 6, 180, "M"),
])
def test_risk_is_independent_of_effect_order_and_preserves_cause_controls(reverse, kind, s, rpn, ap):
    from app.utils.fmea_graph import build_rpn_rows

    nodes = [
        {"type": "FailureMode", "id": "m"},
        {"type": "FailureEffect", "id": "a", "severity": 4,
         "severity_plant": 4, "severity_customer": 3, "severity_user": 2},
        {"type": "FailureEffect", "id": "b", "severity": 6,
         "severity_plant": 6, "severity_customer": 9, "severity_user": 2},
        {"type": "FailureCause", "id": "c1", "occurrence": 6},
        {"type": "FailureCause", "id": "c2", "occurrence": 9},
        {"type": "DetectionControl", "id": "d1", "detection": 5},
        {"type": "DetectionControl", "id": "d2", "detection": 2},
    ]
    edges = [
        {"type": "EFFECT_OF", "source": "m", "target": eid}
        for eid in ("ba" if reverse else "ab")
    ] + [
        {"type": "CAUSE_OF", "source": "c1", "target": "m"},
        {"type": "CAUSE_OF", "source": "c2", "target": "m"},
        {"type": "DETECTED_BY", "source": "c1", "target": "d1"},
        {"type": "DETECTED_BY", "source": "m", "target": "d2"},
    ]
    assert build_rpn_rows(nodes, edges, kind) == [
        {"severity": s, "occurrence": 6, "detection": 5},
        {"severity": s, "occurrence": 9, "detection": 2},
    ]
    doc = _make_mock_fmea(fmea_id="doc", document_no="F", fmea_type=kind,
                          graph_data={"nodes": nodes, "edges": edges})
    stats = JSONBRepository(None)._aggregate_stats([doc])
    assert stats["avg_rpn"] == rpn
    assert stats["ap_distribution"][ap] == 1


@pytest.mark.parametrize(("details", "expected"), [
    ({}, 9),
    ({"severity_customer": None}, 0),
    ({"severity_customer": 4.5}, 0),
    ({"effect_assessments": {"customer": {"status": "pending_verification"}}}, 0),
    ({"effect_assessments": {"customer": {"status": "no_impact"}}}, 0),
    ({"effect_assessments": {"customer": {"status": "no_impact", "evidence": "复核记录"}}}, 6),
])
def test_unresolved_effect_prevents_rating_even_with_another_valid_effect(details, expected):
    from app.utils.fmea_graph import GraphRisk

    nodes = [
        {"id": "m", "type": "FailureMode"},
        {"id": "e1", "type": "FailureEffect", "severity": 4},
        {"id": "e2", "type": "FailureEffect", "severity": 10,
         "severity_plant": 6, "severity_customer": 9, "severity_user": 5, **details},
        {"id": "c", "type": "FailureCause", "occurrence": 6},
        {"id": "d", "type": "DetectionControl", "detection": 5},
    ]
    edges = [
        {"type": "EFFECT_OF", "source": "m", "target": "e1"},
        {"type": "EFFECT_OF", "source": "m", "target": "e2"},
        {"type": "CAUSE_OF", "source": "c", "target": "m"},
        {"type": "DETECTED_BY", "source": "c", "target": "d"},
    ]
    risk = GraphRisk(nodes, edges, "PFMEA").metrics("m")
    assert risk["severity"] == expected
    assert risk["rpn"] == expected * 30
    assert risk["ap"] == compute_ap(expected, 6, 5)


@pytest.mark.asyncio
async def test_missing_product_line_cannot_request_global_neo4j_stats():
    from app.graph.neo4j_repository import Neo4jRepository

    driver = MagicMock()
    with pytest.raises(ValueError, match="product_line_code"):
        await Neo4jRepository(driver).get_cross_fmea_stats(None)
    driver.session.assert_not_called()


@pytest.mark.asyncio
async def test_neo4j_impact_chain_keeps_original_severity_without_projection_fields():
    from app.graph.neo4j_repository import Neo4jRepository

    driver = MagicMock()
    session = driver.session.return_value.__aenter__.return_value
    session.run.return_value.single.return_value = {
        "nodes": [{"node_id": "mode"}, {"node_id": "e", "severity": 6, "risk_severity": 9}],
        "edges": [{"source": "mode", "target": "e", "type": "EFFECT_OF"}],
    }
    chain = await Neo4jRepository(driver).get_impact_chain("doc", "mode")
    assert chain["nodes"] == [{"node_id": "mode"}, {"node_id": "e", "severity": 6}]


@pytest.mark.parametrize("direction", ["impact", "cause"])
async def test_chains_index_edges_once_and_preserve_parallel_edges(direction):
    class Edges(list):
        passes = 0

        def __iter__(self):
            self.passes += 1
            return super().__iter__()

    nodes = [{"id": str(i)} for i in range(64)]
    edges = Edges({"source": str(i), "target": str(j), "type": "HAS_CHILD"}
                  for i in range(64) for j in range(64) if i != j)
    edges.append(edges[0].copy())
    doc = types.SimpleNamespace(graph_data={"nodes": nodes, "edges": edges})
    repo = JSONBRepository(None)
    repo._get_fmea = AsyncMock(return_value=doc)
    result = await getattr(repo, f"get_{direction}_chain")("doc", "0")
    assert len(result["nodes"]) == len(nodes)
    assert len(result["edges"]) == len(edges)
    assert edges.passes == 1


@pytest.mark.parametrize("direction", ["impact", "cause"])
async def test_neo4j_chains_bounded_in_both_directions(direction):
    from fastapi import HTTPException
    from app.core.fmea_limits import MAX_NODES, MAX_EDGES
    from app.graph.neo4j_repository import Neo4jRepository

    driver = MagicMock()
    session = driver.session.return_value.__aenter__.return_value
    nodes = [{"node_id": str(i)} for i in range(5)]
    edges = [{"source": str(i), "target": str(i+1), "type": "HAS_CHILD"} for i in range(4)]
    record = {"nodes": nodes, "edges": edges + edges}
    session.run.return_value.single.return_value = record
    chain = getattr(Neo4jRepository(driver), f"get_{direction}_chain")
    downstream = direction == "impact"
    result = await chain("doc", "0" if downstream else "4")
    assert result["nodes"] == (nodes[:4] if downstream else nodes[:0:-1])
    assert result["edges"] == (edges[:3] if downstream else edges[:0:-1])
    query = session.run.call_args.args[0]
    assert 0 < query.timeout <= 5 and "[*" not in str(query)
    assert "LIMIT $node_limit" in str(query) and "LIMIT $edge_limit" in str(query)
    assert str(query).count("fmea_id: $fid") >= 3
    assert session.run.call_args.kwargs == dict(fid="doc", node_limit=MAX_NODES+1, edge_limit=MAX_EDGES+1)
    for key, cap in (("nodes", MAX_NODES), ("edges", MAX_EDGES)):
        session.run.return_value.single.return_value = {**record, key: [record[key][0]] * (cap+1)}
        with pytest.raises(HTTPException) as error:
            await chain("doc", "0")
        assert error.value.status_code == 422
