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
