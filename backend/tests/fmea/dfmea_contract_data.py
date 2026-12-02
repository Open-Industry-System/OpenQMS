"""DFMEA 人工门禁共用样件；每个用例读取独立的图。"""
import json
from pathlib import Path


def pump_graph():
    path = Path(__file__).parent / "fixtures" / "dfmea-pump.json"
    return json.loads(path.read_text(encoding="utf-8"))


def node(graph, node_id):
    return next(item for item in graph["nodes"] if item["id"] == node_id)
