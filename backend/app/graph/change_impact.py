"""Single-document change simulation shared by JSONB and the Neo4j projection."""

from collections import defaultdict, deque

from app.schemas.change_impact import AffectedNode, ChangeImpactResult, ImpactSummary
from app.utils.fmea_graph import GraphRisk, rating_or_zero, read_effect_severity

_DOWNSTREAM = {"HAS_FUNCTION", "FUNCTION_MAPPED_TO", "HAS_FAILURE_MODE", "EFFECT_OF",
               "HAS_PROCESS_STEP", "HAS_CHILD"}
_UPSTREAM = {"CAUSE_OF", "PREVENTED_BY", "DETECTED_BY", "OPTIMIZED_BY"}
_AP_RANK = {"L": 1, "M": 2, "H": 3}


def empty_impact() -> ChangeImpactResult:
    return ChangeImpactResult(affected_nodes=[], summary=ImpactSummary(
        total_affected=0, failure_modes_affected=0, controls_affected=0,
        ap_upgraded_count=0, max_hop_distance=0,
    ))


def _risk_change(graph: GraphRisk, start: dict, mode_id: str, field: str | None, value: str | None):
    kind = start["type"]
    if kind in ("Component", "ProcessStep") and field == "design_parameter":
        return {"needs_reassessment": True, "reason": f"{kind} design_parameter changed"}

    if kind == "FailureEffect" and field == "severity":
        old = read_effect_severity(start, graph.fmea_type)
    elif kind == "FailureCause" and field == "detection":
        control = graph.detections.get(start["id"], graph.detections.get(mode_id))
        old = graph.nodes.get(control, {}).get("detection")
    elif (kind, field) in (("FailureCause", "occurrence"), ("DetectionControl", "detection")):
        old = start.get(field)
    else:
        return None

    old = rating_or_zero(old)
    try:
        proposed = int(value)
    except (TypeError, ValueError):
        proposed = None
    if not old or not rating_or_zero(proposed):
        return {"field": field, "old_value": old, "needs_reassessment": True}

    before = graph.metrics(mode_id)
    after = graph.metrics(mode_id, (start["id"], field, proposed))
    result = {"field": field, "old_value": old, "new_value": proposed,
              "old_ap": before["ap"], "new_ap": after["ap"]}
    if not before["ap"] or not after["ap"]:
        result["needs_reassessment"] = True
    return result


def _paths(graph: GraphRisk, edges: list[dict], start: dict, rating: bool):
    """Yield each target once, by its shortest allowed path, including both endpoints."""
    node_id = start["id"]
    from_control = start["type"] == "DetectionControl"
    down, up = defaultdict(list), defaultdict(list)
    for edge in edges:
        src, dst, rel = edge.get("source"), edge.get("target"), edge.get("type")
        if src not in graph.nodes or dst not in graph.nodes:
            continue
        if rel in _DOWNSTREAM or (rating and rel == "CAUSE_OF" and src == node_id):
            down[src].append(dst)
        if not rating:
            continue
        if rel in _UPSTREAM or (rel == "EFFECT_OF" and dst == node_id):
            up[dst].append(src)
        # Control <- DETECTED_BY - cause - CAUSE_OF -> mode. Stop at the
        # mode so other causes with their own controls are not pulled in.
        if from_control and rel == "CAUSE_OF":
            up[src].append(dst)

    seen = {node_id}
    queue = deque([(node_id, [start.get("name") or node_id], "downstream", down)])
    if rating:
        queue.append((node_id, [start.get("name") or node_id], "upstream", up))
    while queue:
        current, path, direction, links = queue.popleft()
        for target in links.get(current, ()):
            if target in seen:
                continue
            seen.add(target)
            node = graph.nodes[target]
            names = [*path, node.get("name") or target]
            yield node, names, direction
            if len(path) < 5 and not (from_control and node["type"] == "FailureMode"):
                queue.append((target, names, direction, links))


def analyze_impact(nodes: list[dict], edges: list[dict], fmea_type: str, node_id: str,
                   change_type: str, field: str | None, value: str | None) -> ChangeImpactResult:
    graph = GraphRisk(nodes, edges, fmea_type)
    start = graph.nodes.get(node_id)
    attribute = change_type == "attribute"
    rating = attribute and field in ("severity", "occurrence", "detection")
    affected = []
    upgrades = 0
    if not start:
        return empty_impact()
    for node, path, direction in _paths(graph, edges, start, rating):
        risk = None
        if attribute and node["type"] == "FailureMode":
            risk = _risk_change(graph, start, node["id"], field, value)
            if risk and risk.get("old_ap") and risk.get("new_ap"):
                upgrades += _AP_RANK[risk["new_ap"]] > _AP_RANK[risk["old_ap"]]
        affected.append(AffectedNode(
            node_id=node["id"], node_type=node["type"], name=node.get("name") or "",
            path=path, impact_type=direction, hop_distance=len(path) - 1, risk_change=risk,
        ))
    return ChangeImpactResult(affected_nodes=affected, summary=ImpactSummary(
        total_affected=len(affected),
        failure_modes_affected=sum(n.node_type == "FailureMode" for n in affected),
        controls_affected=sum(n.node_type in ("PreventionControl", "DetectionControl") for n in affected),
        ap_upgraded_count=upgrades,
        max_hop_distance=max((n.hop_distance for n in affected), default=0),
    ))
