"""Shared limits for FMEA input, JSONB writes and asynchronous projection."""
import json
from collections import Counter

MAX_GRAPH_BYTES = 2 * 1024 * 1024
MAX_NODES = 2_000
MAX_EDGES = 5_000
MAX_DEGREE = 256
MAX_TEXT = 8_192
MAX_DEPTH = 12
MAX_COLLECTION = 256
MAX_VALUES = 120_000


def check_graph_limits(graph: dict) -> None:
    """Reject excess work before constructing nested models or walking relationships."""
    if not isinstance(graph, dict):
        raise ValueError("FMEA 图必须为对象")
    nodes, edges = graph.get("nodes", []), graph.get("edges", [])
    if not isinstance(nodes, list) or len(nodes) > MAX_NODES:
        raise ValueError(f"FMEA 节点列表最多 {MAX_NODES} 项")
    if not isinstance(edges, list) or len(edges) > MAX_EDGES:
        raise ValueError(f"FMEA 边列表最多 {MAX_EDGES} 项")

    remaining = MAX_VALUES

    def check(value, depth: int) -> None:
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > MAX_DEPTH:
            raise ValueError("FMEA 图嵌套过深或字段过多")
        if isinstance(value, str) and len(value) > MAX_TEXT:
            raise ValueError(f"FMEA 单个文本最多 {MAX_TEXT} 字符")
        if isinstance(value, (dict, list)):
            if value is not nodes and value is not edges and len(value) > MAX_COLLECTION:
                raise ValueError(f"FMEA 子集合最多 {MAX_COLLECTION} 项")
            if isinstance(value, dict):
                for key, item in value.items():
                    if not isinstance(key, str) or len(key) > 256:
                        raise ValueError("FMEA 字段名过长或无效")
                    check(item, depth + 1)
            else:
                for item in value:
                    check(item, depth + 1)

    check(graph, 0)
    ids = set()
    for node in nodes:
        node_id = node.get("id") if isinstance(node, dict) else None
        if not isinstance(node_id, str) or not node_id or len(node_id) > 256 or node_id in ids:
            raise ValueError("FMEA 节点 ID 必须唯一、非空且不超过 256 字符")
        ids.add(node_id)

    degree: Counter[str] = Counter()
    for edge in edges:
        for field in ("source", "target"):
            endpoint = edge.get(field) if isinstance(edge, dict) else None
            if not isinstance(endpoint, str) or not endpoint or len(endpoint) > 256:
                raise ValueError("FMEA 边端点必须非空且不超过 256 字符")
            degree[endpoint] += 1
            if degree[endpoint] > MAX_DEGREE:
                raise ValueError(f"FMEA 单个节点入度与出度之和最多 {MAX_DEGREE}")

    encoded = json.dumps(graph, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode("utf-8")) > MAX_GRAPH_BYTES:
        raise ValueError("FMEA 图超过 2 MiB")
