import json

from app.services.graph_projection_service import build_cypher_sync


def test_build_cypher_sync_basic_structure():
    """The generated Cypher sequence contains DELETE + FMEDocument + nodes + edges."""
    statements = build_cypher_sync(
        fmea_id="f1", document_no="PFMEA-001", title="Test",
        fmea_type="PFMEA", product_line_code="DC-DC-100",
        product_line_name="DC-DC power module",
        status="approved", version=1,
        graph_data={
            "nodes": [
                {"id": "n1", "type": "FailureMode", "name": "Cold weld joint"},
                {"id": "n2", "type": "FailureEffect", "name": "Loss of function"},
            ],
            "edges": [
                {"source": "n1", "target": "n2", "type": "EFFECT_OF"},
            ],
        },
    )

    # 1 DELETE + 1 FMEDocument + (2 nodes × 2 each) + 1 edge = 7 statements
    assert len(statements) == 7

    # statement 1 is DELETE
    assert "DETACH DELETE" in statements[0][0]

    # statement 2 is FMEDocument
    assert "CREATE (d:FMEDocument" in statements[1][0]

    # check the edge statements
    edge_statements = [s for s in statements if "EFFECT_OF" in s[0]]
    assert len(edge_statements) == 1


def test_build_cypher_sync_empty_graph():
    """Empty graph_data returns only the DELETE statement."""
    statements = build_cypher_sync(
        fmea_id="f1", document_no="PFMEA-001", title="Test",
        fmea_type="PFMEA", product_line_code="DC-DC-100",
        product_line_name="DC-DC power module",
        status="approved", version=1,
        graph_data={"nodes": [], "edges": []},
    )
    assert len(statements) == 1
    assert "DETACH DELETE" in statements[0][0]


def test_build_cypher_sync_skips_unknown_node_type():
    """Unknown node types are skipped, no Cypher generated."""
    statements = build_cypher_sync(
        fmea_id="f1", document_no="PFMEA-001", title="Test",
        fmea_type="PFMEA", product_line_code="DC-DC-100",
        product_line_name="DC-DC power module",
        status="approved", version=1,
        graph_data={
            "nodes": [
                {"id": "n1", "type": "UnknownType", "name": "Unknown"},
                {"id": "n2", "type": "FailureMode", "name": "Cold weld joint"},
            ],
            "edges": [],
        },
    )
    # 1 DELETE + 1 FMEDocument + 1 valid node (2 statements) = 4
    assert len(statements) == 4
    node_create_statements = [s for s in statements if "CREATE (n:GraphNode" in s[0]]
    assert len(node_create_statements) == 1


def test_build_cypher_sync_skips_unknown_edge_type():
    """Unknown edge types are skipped."""
    statements = build_cypher_sync(
        fmea_id="f1", document_no="PFMEA-001", title="Test",
        fmea_type="PFMEA", product_line_code="DC-DC-100",
        product_line_name="DC-DC power module",
        status="approved", version=1,
        graph_data={
            "nodes": [
                {"id": "n1", "type": "FailureMode", "name": "Cold weld joint"},
                {"id": "n2", "type": "FailureEffect", "name": "Loss of function"},
            ],
            "edges": [
                {"source": "n1", "target": "n2", "type": "UNKNOWN_EDGE"},
            ],
        },
    )
    # no statements for unknown edges
    edge_statements = [s for s in statements if "UNKNOWN_EDGE" in s[0]]
    assert len(edge_statements) == 0


def test_build_cypher_sync_skips_edge_with_missing_node():
    """Edges whose source/target is not among the nodes are skipped."""
    statements = build_cypher_sync(
        fmea_id="f1", document_no="PFMEA-001", title="Test",
        fmea_type="PFMEA", product_line_code="DC-DC-100",
        product_line_name="DC-DC power module",
        status="approved", version=1,
        graph_data={
            "nodes": [
                {"id": "n1", "type": "FailureMode", "name": "Cold weld joint"},
            ],
            "edges": [
                {"source": "n1", "target": "n_missing", "type": "EFFECT_OF"},
            ],
        },
    )
    edge_statements = [s for s in statements if "EFFECT_OF" in s[0]]
    assert len(edge_statements) == 0


def test_build_cypher_sync_control_label_mapping():
    """PreventionControl/DetectionControl maps to the Control label."""
    statements = build_cypher_sync(
        fmea_id="f1", document_no="PFMEA-001", title="Test",
        fmea_type="PFMEA", product_line_code="DC-DC-100",
        product_line_name="DC-DC power module",
        status="approved", version=1,
        graph_data={
            "nodes": [
                {"id": "n1", "type": "PreventionControl", "name": "Parameter monitoring"},
                {"id": "n2", "type": "DetectionControl", "name": "AOIinspection"},
            ],
            "edges": [],
        },
    )
    node_creates = [s for s in statements if "CREATE (n:GraphNode" in s[0]]
    assert len(node_creates) == 2
    assert ":GraphNode:Control" in node_creates[0][0]
    assert ":GraphNode:Control" in node_creates[1][0]


def test_build_cypher_sync_includes_product_line_name():
    """FMEDocument CREATE statement params must contain product_line_name."""
    statements = build_cypher_sync(
        fmea_id="f1", document_no="PFMEA-001", title="Test",
        fmea_type="PFMEA", product_line_code="DC-DC-100",
        product_line_name="DC-DC power module",
        status="approved", version=1,
        graph_data={"nodes": [{"id": "n1", "type": "FailureMode", "name": "Test"}], "edges": []},
    )
    doc_statements = [s for s in statements if "CREATE (d:FMEDocument" in s[0]]
    assert len(doc_statements) == 1
    _, params = doc_statements[0]
    assert "product_line_name" in params
    assert params["product_line_name"] == "DC-DC power module"


def test_build_cypher_sync_serializes_explicit_characteristics_without_graph_schema_changes():
    """Neo4j property is deterministic JSON, while JSONB stays the source payload."""
    characteristics = [
        {
            "id": "char-b",
            "kind": "product",
            "name": "Placement offset",
            "specification": "≤0.05",
            "unit": "mm",
            "classification": None,
            "reference": "DWG-01",
            "related_product_characteristic_ids": [],
        }
    ]
    statements = build_cypher_sync(
        fmea_id="f1", document_no="PFMEA-001", title="Test",
        fmea_type="PFMEA", product_line_code="DC-DC-100",
        product_line_name="DC-DC power module",
        status="approved", version=1,
        graph_data={
            "nodes": [
                {"id": "n1", "type": "ProcessStepFunction", "name": "Accurate placement", "characteristics": characteristics},
                {"id": "n2", "type": "FailureMode", "name": "Cold solder joint"},
                {"id": "n3", "type": "FailureCause", "name": "Historic cause", "characteristics": None},
            ],
            "edges": [],
        },
    )

    node_properties = [params["props"] for cypher, params in statements if "CREATE (n:GraphNode" in cypher]
    projected = next(props for props in node_properties if props["node_id"] == "n1")
    legacy = next(props for props in node_properties if props["node_id"] == "n2")
    null_legacy = next(props for props in node_properties if props["node_id"] == "n3")
    assert json.loads(projected["characteristics_json"]) == characteristics
    assert projected["characteristics_json"] == json.dumps(
        characteristics, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    assert "characteristics_json" not in legacy
    assert "characteristics_json" not in null_legacy
