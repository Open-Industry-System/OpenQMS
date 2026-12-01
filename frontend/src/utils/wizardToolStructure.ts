import type { GraphNode, GraphEdge } from "../types";

/** target structure node type mapped per tool (only structure tools produce one). */
export type StructureNodeType = "Interface" | "DesignParameter";

/** HAS_PARAMETER valid edge source: structure node types. */
const STRUCTURE_PARENT_TYPES = new Set(["System", "Subsystem", "Component"]);

/**
 * tools among the selection that map to the given nodeType (deduplicated, order kept).
 * toolStructureMap: { stored tool value: node type }(from i18n, includes keys in both languages).
 */
export function toolsRequiringNodeType(
  selectedTools: string[],
  toolStructureMap: Record<string, string>,
  nodeType: StructureNodeType,
): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const tool of selectedTools) {
    if (toolStructureMap[tool] === nodeType && !seen.has(tool)) {
      seen.add(tool);
      out.push(tool);
    }
  }
  return out;
}

/**
 * structure gaps from the selected tools: tool -> required nodeType, where that nodeType has no instance attached via
 * HAS_PARAMETER to a structure node. Matching the target type is not enough - the source
 * must exist and be a structure node (System/Subsystem/Component), otherwise broken edges (e.g. FailureCause→Interface
 * or a dangling source) would wrongly hide the gap. Detached nodes do not count.
 */
export function structureGapsForTools(
  selectedTools: string[],
  toolStructureMap: Record<string, string>,
  nodes: GraphNode[],
  edges: GraphEdge[],
): Array<{ tool: string; nodeType: StructureNodeType }> {
  const nodeById = new Map(nodes.map((nd) => [nd.id, nd]));
  const attachedCountByType = new Map<string, number>();
  for (const ed of edges) {
    if (ed.type !== "HAS_PARAMETER") continue;
    const target = nodeById.get(ed.target);
    const source = nodeById.get(ed.source);
    if (!target || !source) continue; // dangling source/target does not count
    if (!STRUCTURE_PARENT_TYPES.has(source.type)) continue; // source non-structure node does not count
    attachedCountByType.set(target.type, (attachedCountByType.get(target.type) ?? 0) + 1);
  }

  const gaps: Array<{ tool: string; nodeType: StructureNodeType }> = [];
  const seenTools = new Set<string>();
  for (const tool of selectedTools) {
    const mapped = toolStructureMap[tool];
    if (mapped !== "Interface" && mapped !== "DesignParameter") continue;
    if (seenTools.has(tool)) continue;
    seenTools.add(tool);
    if ((attachedCountByType.get(mapped) ?? 0) === 0) {
      gaps.push({ tool, nodeType: mapped });
    }
  }
  return gaps;
}

/**
 * pick the attach parent for Interface/DesignParameter: Component first, then System/Subsystem.
 * returns null without structure nodes (caller should ask the user to build the structure first; no detached nodes are created).
 */
export function pickParamParent(nodes: GraphNode[]): GraphNode | null {
  return (
    nodes.find((nd) => nd.type === "Component") ??
    nodes.find((nd) => nd.type === "System") ??
    nodes.find((nd) => nd.type === "Subsystem") ??
    null
  );
}

/**
 * pure function building an Interface/DesignParameter node attached to parent + HAS_PARAMETER edge.
 * idFactory injected so the pure function does not touch crypto (tests can pass a fixed id).
 * The component addAttachedParamNode is a thin wrapper around this function (gets parent, calls updateGraphData).
 */
export function buildAttachedParamNode(
  parent: GraphNode,
  nodeType: StructureNodeType,
  idFactory: () => string,
): { node: GraphNode; edge: GraphEdge } {
  const id = idFactory();
  const node: GraphNode = {
    id,
    type: nodeType,
    name: "", // the component layer fills the name via i18n typeLabels; the pure function stays free of i18n
    severity: 0,
    occurrence: 0,
    detection: 0,
    ...(nodeType === "Interface" ? { interface_type: "physical" } : {}),
  };
  const edge: GraphEdge = { source: parent.id, target: id, type: "HAS_PARAMETER" };
  return { node, edge };
}
