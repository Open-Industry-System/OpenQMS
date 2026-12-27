"""Resource and relationship contracts shared by PFMEA and DFMEA."""
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.core.fmea_limits import MAX_DEGREE, MAX_EDGES, MAX_NODES, MAX_TEXT
from app.schemas.fmea import FMEAUpdate
from app.services.fmea_service import _apply_fmea_update, _validate_step6_optimization
from app.services.graph_projection_service import PROJECTION_BATCH_SIZE, build_cypher_sync


def node(index, name="原因"):
    return {"id": str(index), "name": name, "type": "FailureCause"}


def edge(source, target):
    return {"source": str(source), "target": str(target), "type": "CAUSE_OF"}


@pytest.mark.parametrize("graph", [
    {"nodes": [node(i) for i in range(MAX_NODES + 1)]},
    {"edges": [edge(i, i + 1) for i in range(MAX_EDGES + 1)]},
    {"edges": [edge(0, i + 1) for i in range(MAX_DEGREE + 1)]},
    {"edges": [edge(i + 1, 0) for i in range(MAX_DEGREE + 1)]},
    {"nodes": [node(1), node(1)]},
    {"nodes": [{**node(1), "design_input": {"key": "a" * (MAX_TEXT + 1)}}]},
    {"nodes": [node(i, "中" * MAX_TEXT) for i in range(90)]},
    {"nodes": [{**node(1), "characteristics": [{}] * 257}]},
])
def test_graph_rejected_before_field_validation(graph):
    with pytest.raises(ValidationError) as exc:
        FMEAUpdate(graph_data=graph)
    assert len(exc.value.errors()) == 1
    assert exc.value.errors()[0]["loc"] == ("graph_data",)


def test_exact_limits_and_normal_save():
    graph = {"nodes": [node(i) for i in range(MAX_NODES)],
             "edges": [edge(i % MAX_NODES, (i + 1) % MAX_NODES) for i in range(MAX_EDGES)]}
    graph["nodes"][0]["name"] = "中" * MAX_TEXT
    assert len(FMEAUpdate(graph_data=graph).graph_data.edges) == MAX_EDGES


async def test_service_rejects_over_budget_before_lock_or_writes():
    db = AsyncMock()
    with pytest.raises(ValueError, match="FMEA"):
        await _apply_fmea_update(db, None, None, {"nodes": [node(1, "x" * (MAX_TEXT + 1))]}, None)
    assert not db.mock_calls


def test_step6_indexes_edges_once_and_keeps_first_cause():
    class Once(list):
        scans = 0

        def __iter__(self):
            self.scans += 1
            return super().__iter__()

    actions = [{"id": str(i), "type": "RecommendedAction", "status": "not_executed"} for i in range(100)]
    edges = Once({"source": src, "target": action["id"], "type": "OPTIMIZED_BY"}
                 for action in actions for src in ("a", "b"))
    _validate_step6_optimization({"nodes": [*actions, {**node("a"), "risk_acceptance_reason": "ok"}, node("b")],
                                  "edges": edges})
    assert edges.scans == 1


def test_projection_bounded_batches_preserve_edge_order_and_ids():
    size = PROJECTION_BATCH_SIZE + 2
    graph = {"nodes": [node(i) for i in range(size)], "edges": [edge(i, i + 1) for i in range(size - 1)]}
    statements = build_cypher_sync("id", "no", "doc", "DFMEA", "pl", "name", "draft", 1, graph)
    batches = statements[2:]
    assert len(batches) == 4
    assert all("UNWIND $rows" in cypher and 0 < len(params["rows"]) <= PROJECTION_BATCH_SIZE
               for cypher, params in batches)
    assert [r["node_id"] for _, params in batches[:2] for r in params["rows"]] == [str(i) for i in range(size)]
    assert [r["edge_index"] for _, params in batches[2:] for r in params["rows"]] == list(range(size - 1))
    with pytest.raises(ValueError, match="FMEA"):
        build_cypher_sync("id", "no", "doc", "DFMEA", "pl", "name", "draft", 1,
                          {"nodes": [node(0)] * (MAX_NODES + 1)})
