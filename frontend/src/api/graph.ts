import client from "./client";

// ========== raw data types (various formats returned by the backend)==========
export interface RawGraphNode {
  id?: string;
  node_id?: string;
  type?: string;
  label?: string;
  name?: string;
  severity?: number;
  occurrence?: number;
  detection?: number;
  ap?: string;
  [key: string]: unknown;
}

export interface RawGraphEdge {
  source: string;
  target: string;
  type?: string;
  label?: string;
}

// ========== render data types (consumed uniformly by GraphCanvas)==========
export interface RenderGraphNode {
  id: string;
  label: string;
  properties: {
    name: string;
    severity?: number;
    occurrence?: number;
    detection?: number;
    ap?: string;
    [key: string]: unknown;
  };
  style?: unknown;
}

export interface RenderGraphEdge {
  source: string;
  target: string;
  label: string;
  properties?: Record<string, unknown>;
}

// ========== conversion layer (flattens JSONB flat structure vs Neo4j nested structure)==========
export function normalizeGraphData(
  rawNodes: Array<Record<string, unknown>>,
  rawEdges: Array<Record<string, unknown>>
): { nodes: RenderGraphNode[]; edges: RenderGraphEdge[] } {
  return {
    nodes: rawNodes
      .map((n) => {
        const id = (n.id as string) ?? (n.node_id as string) ?? "";
        const label = (n.type as string) ?? (n.label as string) ?? "";
        const props = (n.properties as Record<string, unknown>) ?? n;
        return {
          id,
          label,
          properties: {
            ...props, // spread first so explicit fields take precedence
            name: (props.name as string) ?? (n.name as string) ?? "",
            severity: (props.severity as number) ?? (n.severity as number),
            occurrence: (props.occurrence as number) ?? (n.occurrence as number),
            detection: (props.detection as number) ?? (n.detection as number),
            ap: (props.ap as string) ?? (n.ap as string),
          },
          style: undefined,
        };
      })
      .filter((n) => n.id !== ""), // drop nodes without valid id
    edges: rawEdges
      .map((e) => ({
        source: (e.source as string) ?? "",
        target: (e.target as string) ?? "",
        label: (e.type as string) ?? (e.label as string) ?? "",
        properties: undefined,
      }))
      .filter((e) => e.source !== "" && e.target !== ""),
  };
}

// ========== compatibility aliases (components should use GraphNode / GraphEdge)==========
export type GraphNode = RenderGraphNode;
export type GraphEdge = RenderGraphEdge;

// ========== API return type (raw data, normalize before use)==========
export interface GraphChainResponse {
  nodes: Array<Record<string, unknown>>;
  edges: Array<Record<string, unknown>>;
}

export interface SimilarNode {
  node_id: string;
  name: string;
  type: string;
  fmea_id: string;
  document_no?: string;
}

export interface CrossFmeaStats {
  total_fmeas: number;
  total_nodes: number;
  node_type_distribution: Record<string, number>;
  ap_distribution: { H: number; M: number; L: number };
  high_ap_nodes: Array<{
    node_id: string;
    name: string;
    ap: string;
    rpn: number;
    fmea_id: string;
    document_no?: string;
  }>;
  avg_rpn: number;
  top_failure_modes: Array<{ name: string; rpn: number; fmea_id: string }>;
}

export async function getImpactChain(
  fmeaId: string,
  nodeId: string
): Promise<GraphChainResponse> {
  const resp = await client.get(`/graph/fmea/${fmeaId}/impact/${nodeId}`);
  return resp.data;
}

export async function getCauseChain(
  fmeaId: string,
  nodeId: string
): Promise<GraphChainResponse> {
  const resp = await client.get(`/graph/fmea/${fmeaId}/cause/${nodeId}`);
  return resp.data;
}

export async function searchSimilarNodes(params: {
  node_type: string;
  name_keyword: string;
  product_line_code: string;
  limit?: number;
}): Promise<SimilarNode[]> {
  const resp = await client.get("/graph/similar", { params });
  return resp.data;
}

export async function getCrossFmeaStats(
  productLineCode: string
): Promise<CrossFmeaStats> {
  const resp = await client.get("/graph/stats", {
    params: { product_line_code: productLineCode },
  });
  return resp.data;
}
