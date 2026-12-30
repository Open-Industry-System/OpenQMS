"""Document-bounded directed walks for both FMEA graph readers."""
from collections import defaultdict, deque

from fastapi import HTTPException

from app.core.fmea_limits import MAX_EDGES, MAX_NODES


def trace_chain(nodes, edges, start: str, *, upstream: bool, projection: bool = False) -> dict:
    """Index once. A reached node is expanded at most once, even in cycles."""
    if len(nodes) > MAX_NODES or len(edges) > MAX_EDGES:
        raise HTTPException(422, "FMEA 图超出链路查询范围，请缩小图规模")
    key = "node_id" if projection else "id"
    node_map = {node[key]: node for node in nodes}
    origin, destination = ("target", "source") if upstream else ("source", "target")
    adjacent = defaultdict(list)
    # Preserve parallel edges in JSONB and the projection's distinct triples.
    seen = set()
    for edge in edges:
        source, target, kind = edge["source"], edge["target"], edge.get("type", "")
        if projection:
            triple = (source, target, kind)
            if triple in seen:
                continue
            seen.add(triple)
        adjacent[edge[origin]].append({"source": source, "target": target, "type": kind})

    found = []
    links = []
    visited = {start}
    queue = deque([(start, 0)])
    while queue:
        current, depth = queue.popleft()
        if current in node_map:
            node = node_map[current]
            if projection:
                node = {k: v for k, v in node.items() if k != "risk_severity"}
            found.append(node)
        if projection and depth == 3:
            continue
        for edge in adjacent[current]:
            links.append(edge)
            other = edge[destination]
            if other not in visited:
                visited.add(other)
                queue.append((other, depth + 1))

    # Neo4j previously returned only nodes belonging to one or more paths.
    return {"nodes": [] if projection and not links else found, "edges": links}
