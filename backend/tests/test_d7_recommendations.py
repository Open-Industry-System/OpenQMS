# backend/tests/test_d7_recommendations.py
import uuid
import pytest
from app.services.capa_service import get_d7_recommendations


@pytest.fixture
def sample_graph():
    """A minimal FMEA graph with one FailureMode, one FailureCause, one PreventionControl."""
    fm_id = str(uuid.uuid4())
    cause_id = str(uuid.uuid4())
    control_id = str(uuid.uuid4())
    func_id = str(uuid.uuid4())

    return {
        "nodes": [
            {"id": func_id, "type": "ProcessStepFunction", "name": "Welding function", "severity": 8, "occurrence": 5, "detection": 6},
            {"id": fm_id, "type": "FailureMode", "name": "Cold weld joint", "severity": 8, "occurrence": 5, "detection": 6},
            {"id": cause_id, "type": "FailureCause", "name": "Welding parameter drift", "severity": 8, "occurrence": 5, "detection": 6},
            {"id": control_id, "type": "PreventionControl", "name": "Welding parameter monitoring", "severity": 8, "occurrence": 5, "detection": 6},
        ],
        "edges": [
            {"source": func_id, "target": fm_id, "type": "HAS_FAILURE_MODE"},
            {"source": cause_id, "target": fm_id, "type": "CAUSE_OF"},
            {"source": cause_id, "target": control_id, "type": "PREVENTED_BY"},
        ],
    }


def test_extract_keywords_basic():
    from app.utils.text import extract_keywords
    result = extract_keywords("Cold weld joint; parameter drift")
    assert "Cold weld joint" in result
    assert "parameter drift" in result


def test_linked_match_returns_failure_cause_and_control(sample_graph):
    capa_data = {
        "fmea_ref_id": uuid.uuid4(),
        "fmea_node_id": sample_graph["nodes"][1]["id"],  # FailureMode
        "d4_root_cause": "Welding parameter drift causes cold weld joints",
        "d5_correction": "Add online monitoring of welding parameters",
        "product_line_code": "DC-DC-100",
    }
    fmea_docs = [
        {
            "fmea_id": capa_data["fmea_ref_id"],
            "document_no": "PFMEA-2026-001",
            "graph_data": sample_graph,
        }
    ]

    results = get_d7_recommendations(capa_data, fmea_docs, allowed_product_lines=["DC-DC-100"])

    assert len(results) >= 1
    rec = results[0]
    assert rec["failure_mode_name"] == "Cold weld joint"
    assert rec["failure_cause_name"] == "Welding parameter drift"
    assert rec["prevention_control_name"] == "Welding parameter monitoring"
    assert rec["match_source"] == "linked"


def test_linked_match_filters_no_cause_fmea():
    """FailureMode without FailureCause should be excluded from linked results."""
    fm_id = str(uuid.uuid4())
    func_id = str(uuid.uuid4())
    graph = {
        "nodes": [
            {"id": func_id, "type": "ProcessStepFunction", "name": "Test function", "severity": 5, "occurrence": 3, "detection": 4},
            {"id": fm_id, "type": "FailureMode", "name": "Failure without cause", "severity": 5, "occurrence": 3, "detection": 4},
        ],
        "edges": [
            {"source": func_id, "target": fm_id, "type": "HAS_FAILURE_MODE"},
        ],
    }
    fmea_id = uuid.uuid4()
    capa_data = {
        "fmea_ref_id": fmea_id,
        "fmea_node_id": fm_id,
        "d4_root_cause": "Test",
        "d5_correction": None,
        "product_line_code": "DC-DC-100",
    }
    fmea_docs = [{"fmea_id": fmea_id, "document_no": "PFMEA-2026-002", "graph_data": graph}]

    results = get_d7_recommendations(capa_data, fmea_docs, allowed_product_lines=["DC-DC-100"])
    # FailureModes without causes are excluded -- no linked hits; with no FMEA hits the rule engine provides the fallback
    assert not any(r["match_source"] == "linked" for r in results)


def test_keyword_match_finds_similar_fmea(sample_graph):
    capa_data = {
        "fmea_ref_id": uuid.uuid4(),  # different FMEA
        "fmea_node_id": None,
        "d4_root_cause": "Welding parameter drift causes cold weld joints",
        "d5_correction": "Add online monitoring of welding parameters",
        "product_line_code": "DC-DC-100",
    }
    other_fmea_id = uuid.uuid4()
    fmea_docs = [
        {
            "fmea_id": other_fmea_id,
            "document_no": "PFMEA-2026-003",
            "graph_data": sample_graph,
        }
    ]

    results = get_d7_recommendations(capa_data, fmea_docs, allowed_product_lines=["DC-DC-100"])

    assert len(results) >= 1
    assert results[0]["match_source"] == "keyword"
    assert "Cold weld joint" in results[0]["failure_mode_name"] or len(results[0]["related_d4_keywords"]) > 0


def test_linked_match_from_failure_cause_node(sample_graph):
    """When fmea_node_id is a FailureCause, find its parent FailureMode via CAUSE_OF forward."""
    cause_id = sample_graph["nodes"][2]["id"]
    capa_data = {
        "fmea_ref_id": uuid.uuid4(),
        "fmea_node_id": cause_id,  # pointing to FailureCause
        "d4_root_cause": "Welding parameter drift",
        "d5_correction": "Add online monitoring of welding parameters",
        "product_line_code": "DC-DC-100",
    }
    fmea_docs = [
        {
            "fmea_id": capa_data["fmea_ref_id"],
            "document_no": "PFMEA-2026-001",
            "graph_data": sample_graph,
        }
    ]

    results = get_d7_recommendations(capa_data, fmea_docs, allowed_product_lines=["DC-DC-100"])

    assert len(results) == 1
    assert results[0]["failure_mode_name"] == "Cold weld joint"
    assert results[0]["failure_cause_name"] == "Welding parameter drift"
    assert results[0]["match_source"] == "linked"


def test_keyword_match_via_failure_cause_name():
    """Keywords matching FailureCause name (not FailureMode name) should still recommend."""
    fm_id = str(uuid.uuid4())
    cause_id = str(uuid.uuid4())
    func_id = str(uuid.uuid4())
    graph = {
        "nodes": [
            {"id": func_id, "type": "ProcessStepFunction", "name": "Welding function", "severity": 8, "occurrence": 5, "detection": 6},
            {"id": fm_id, "type": "FailureMode", "name": "Cold weld joint", "severity": 8, "occurrence": 5, "detection": 6},
            {"id": cause_id, "type": "FailureCause", "name": "Welding parameter drift causes poor contact", "severity": 8, "occurrence": 5, "detection": 6},
        ],
        "edges": [
            {"source": func_id, "target": fm_id, "type": "HAS_FAILURE_MODE"},
            {"source": cause_id, "target": fm_id, "type": "CAUSE_OF"},
        ],
    }
    fmea_id = uuid.uuid4()
    capa_data = {
        "fmea_ref_id": uuid.uuid4(),  # different FMEA (not linked)
        "fmea_node_id": None,
        "d4_root_cause": "Welding parameter drift",
        "d5_correction": None,
        "product_line_code": "DC-DC-100",
    }
    fmea_docs = [{"fmea_id": fmea_id, "document_no": "PFMEA-2026-005", "graph_data": graph}]

    results = get_d7_recommendations(capa_data, fmea_docs, allowed_product_lines=["DC-DC-100"])

    # "Welding parameter drift" matches the FailureCause name, so FailureMode "Cold weld joint" should be recommended
    assert len(results) >= 1
    assert any(r["failure_mode_name"] == "Cold weld joint" for r in results)


def test_empty_graph_returns_empty():
    capa_data = {
        "fmea_ref_id": uuid.uuid4(),
        "fmea_node_id": None,
        "d4_root_cause": "Test cause",
        "d5_correction": None,
        "product_line_code": "DC-DC-100",
    }
    fmea_docs = [
        {
            "fmea_id": capa_data["fmea_ref_id"],
            "document_no": "PFMEA-2026-004",
            "graph_data": {"nodes": [], "edges": []},
        }
    ]

    results = get_d7_recommendations(capa_data, fmea_docs, allowed_product_lines=["DC-DC-100"])
    # empty graph -> no FMEA hits; the rule-engine fallback may produce rule recommendations, but no linked/keyword
    assert not any(r["match_source"] in ("linked", "keyword") for r in results)


def test_product_line_filter_excludes():
    capa_data = {
        "fmea_ref_id": uuid.uuid4(),
        "fmea_node_id": None,
        "d4_root_cause": "Welding parameter drift",
        "d5_correction": None,
        "product_line_code": "DC-DC-100",
    }
    fmea_docs = []  # no FMEAs in allowed list

    results = get_d7_recommendations(capa_data, fmea_docs, allowed_product_lines=["OTHER-LINE"])
    # the product line filter excluded every FMEA -> no FMEA hits; the rule-engine fallback reads no FMEA and keeps isolation
    assert not any(r["match_source"] in ("linked", "keyword") for r in results)


def test_rule_engine_fallback_when_no_fmea_match():
    """Without FMEA hits the D7 rule-engine fallback yields confirmable/skippable preventive suggestions (US-E2E-01 defect 5)."""
    capa_data = {
        "fmea_ref_id": None,
        "fmea_node_id": None,
        "d4_root_cause": "Incoming bolt dimensions out of tolerance",
        "d5_correction": "Tighten the bolt dimension tolerance",
        "product_line_code": "DC-DC-100",
    }
    results = get_d7_recommendations(capa_data, [], allowed_product_lines=["DC-DC-100"])
    assert len(results) > 0
    for r in results:
        assert r["match_source"] == "rule"
        assert r["fmea_id"] is None
        assert r["fmea_document_no"] is None
        assert r["failure_mode_node_id"].startswith("rule:")
        assert r["suggested_prevention"]  # non-empty suggestion text


def test_rule_engine_fallback_skipped_when_fmea_match_exists(sample_graph):
    """FMEA With FMEA hits the rule-engine fallback is not triggered, keeping FMEA-sourced recommendations pure."""
    capa_data = {
        "fmea_ref_id": uuid.uuid4(),
        "fmea_node_id": sample_graph["nodes"][1]["id"],
        "d4_root_cause": "Welding parameter drift causes cold weld joints",
        "d5_correction": "Add online monitoring of welding parameters",
        "product_line_code": "DC-DC-100",
    }
    fmea_docs = [
        {"fmea_id": capa_data["fmea_ref_id"], "document_no": "PFMEA-2026-001", "graph_data": sample_graph}
    ]
    results = get_d7_recommendations(capa_data, fmea_docs, allowed_product_lines=["DC-DC-100"])
    assert any(r["match_source"] == "linked" for r in results)
    assert not any(r["match_source"] == "rule" for r in results)
