import type { GraphNode, GraphEdge } from "../types";

/**
 * DFMEA DFMEA wizard step 1 structure tree render order.
 *
 * Edges are the source of truth; structure nodes are traversed DFS (each parent followed by its own children);
 * each parent subtree stays contiguous, avoiding components of subsystem A ending up below subsystem B”
 * misplacement (sorting by depth alone would collect all Components after all Subsystems).
 *
 * Dangling edges (source/target not in structureNodes) are ignored; detached nodes (no parent edge)
 * are traversed as roots; nodes still unvisited are appended at the end so they always render.
 */
export function orderStructureNodes(
  structureNodes: GraphNode[],
  edges: GraphEdge[],
): GraphNode[] {
  const ids = new Set(structureNodes.map((n) => n.id));
  const nodeById = new Map(structureNodes.map((n) => [n.id, n] as const));

  const childrenOf: Record<string, string[]> = {};
  const hasParent = new Set<string>();
  for (const e of edges) {
    if (
      e.type !== "HAS_PROCESS_STEP" &&
      e.type !== "HAS_WORK_ELEMENT" &&
      e.type !== "HAS_PARAMETER"
    ) {
      continue;
    }
    if (!ids.has(e.source) || !ids.has(e.target)) continue;
    (childrenOf[e.source] ??= []).push(e.target);
    hasParent.add(e.target);
  }

  const visited = new Set<string>();
  const ordered: GraphNode[] = [];
  const walk = (id: string) => {
    if (visited.has(id)) return;
    visited.add(id);
    const nd = nodeById.get(id);
    if (nd) ordered.push(nd);
    for (const childId of childrenOf[id] ?? []) walk(childId);
  };

  // Roots in their original array order.
  for (const n of structureNodes) {
    if (!hasParent.has(n.id)) walk(n.id);
  }
  // Safety net: any node not reached (e.g. a cycle, or a parent edge to a
  // non-structure node) still renders.
  for (const n of structureNodes) {
    if (!visited.has(n.id)) ordered.push(n);
  }
  return ordered;
}