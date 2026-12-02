"""PV-42 PFMEA 门禁样件，与浏览器测试共用。"""

import json
from pathlib import Path

# 影响适用性、验证证据、工序归属及来源等测试资料使用易读的样件字段。
# 样件用于准备目标行为的测试数据，公共读写入口的断言采用已存在的字段或可见结果。
_FIXTURE = Path(__file__).with_name("fixtures") / "pfmea-pump.json"


def pump_graph():
    """每次读取一份独立的样件。"""
    return json.loads(_FIXTURE.read_text(encoding="utf-8"))


def node(graph, node_id):
    return next(item for item in graph["nodes"] if item["id"] == node_id)


def remove_node(graph, node_id):
    graph["nodes"].remove(node(graph, node_id))
    graph["edges"][:] = [edge for edge in graph["edges"] if node_id not in (edge["source"], edge["target"])]


def structured_pump_graph(*, include_process=False, include_op30=False):
    """Prepare a canonical PFMEA with explicit assessment on each eligible function."""
    from uuid import uuid4

    graph = pump_graph()
    for item in graph["nodes"]:
        if item["type"] in ("ProcessStepFunction", "ProcessWorkElementFunction"):
            item["characteristics"] = []

    product_id = str(uuid4())
    node(graph, "op20-function")["characteristics"] = [{
        "id": product_id,
        "kind": "product",
        "name": "密封圈装配到位",
        "classification": "SC",
        "specification": "整圈正确入槽",
    }]
    if include_process:
        node(graph, "machine-function")["characteristics"] = [{
            "id": str(uuid4()),
            "kind": "process",
            "name": "导向套定位间隙",
            "specification": "≤ 0.10",
            "unit": "mm",
            "related_product_characteristic_ids": [product_id],
        }]
    if include_op30:
        node(graph, "op30-function")["characteristics"] = [{
            "id": str(uuid4()), "kind": "product", "name": "泵体泄漏量",
        }]
    return graph


def accepted_control(version, step_id, function_id, authored_fields=None):
    """Seed a CP row with an explicit reference to an existing approved source."""
    from app.services.cp_characteristic_mapping import derive_cp_items

    mapping = derive_cp_items(
        fmea_id=version.fmea_id, fmea_type="PFMEA", graph=version.snapshot, step_ids=(step_id,),
    )
    assert not any(issue.blocking for issue in mapping.issues)
    candidate, = [item for item in mapping.items if item.source_ref.function_id == function_id]
    source_ref = candidate.source_ref.model_copy(update={"accepted_source_version_id": version.version_id})
    return {
        **(authored_fields or {}),
        **candidate.fields,
        "source_fmea_node_id": step_id,
        "source_characteristic_ref": source_ref.model_dump(mode="json"),
    }


def sync_payload(preview, *candidates, source_version_id=None):
    return {
        "source_fmea_version_id": source_version_id or preview["source_fmea_version_id"],
        "expected_lock_version": preview["expected_lock_version"],
        "preview_digest": preview["preview_digest"],
        "selected_candidate_keys": [candidate["candidate_key"] for candidate in candidates],
    }
