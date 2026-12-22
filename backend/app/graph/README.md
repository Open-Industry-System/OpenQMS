# graph/

## Responsibility

Read-side abstraction over the FMEA graph. The same graph lives in two
places — embedded in each `fmea_documents.graph_data` JSONB column, and
projected into Neo4j by the graph sync worker — and this package
exposes one `FMEAGraphRepository` interface so callers do not care
which backend they are talking to. Operations are AIAG-VDA aware:
impact / cause chains, similar-node search across FMEAs, change-impact
analysis with AP (Action Priority) recomputation.

## File Organisation

- **`repository.py`** — `FMEAGraphRepository` ABC. The contract:
  `get_impact_chain`, `get_cause_chain`, `find_similar_nodes`,
  `find_similar_nodes_advanced`, `get_cross_fmea_stats`,
  `get_global_stats`, `analyze_change_impact`.
- **`jsonb_repository.py`** — `JSONBRepository` reads `graph_data`
  directly from PostgreSQL and traverses with BFS in Python. No Neo4j
  required; the default in dev and the fallback when Neo4j is
  unavailable.
- **`neo4j_repository.py`** — `Neo4jRepository` issues Cypher against
  the projection. Requires the graph sync worker to have caught up.
- **`neo4j_driver.py`** — async Neo4j driver singleton:
  `get_neo4j_driver`, `close_neo4j_driver`, and `ensure_constraints`
  (idempotent uniqueness constraints + indexes).
- **`deps.py`** — `get_graph_repository` Depends. Selects the backend
  from `settings.GRAPH_REPOSITORY` (`"neo4j"` or otherwise JSONB) and
  injects the appropriate session / driver.

## Public Interface

API routers (`api/fmea.py`, `api/change_impact.py`, `api/graph.py`,
`api/search.py`) and services (`graph_projection_service`,
`recommendation_*`) consume the repository through Depends:

```
repo: FMEAGraphRepository = Depends(get_graph_repository)
```

All methods are `async`. Inputs are typed (`uuid.UUID` for `fmea_id`,
plain `str` for node ids and product-line codes). Outputs are plain
`dict`s mirroring `{nodes: [...], edges: [...]}`, lists of node dicts
for similarity search, or the `ChangeImpactResult` Pydantic schema for
`analyze_change_impact`. The two implementations return structurally
identical payloads — switching backends does not change the API
response shape.

## Conventions & Constraints

- **Read-only.** This package never writes to PostgreSQL or Neo4j.
  Writes to `graph_data` happen in `services/fmea_service`; Neo4j
  writes happen in `services/graph_projection_service`. The repository
  is the read interface.
- **Backend selection is config-only.** Callers do not branch on
  `settings.GRAPH_REPOSITORY`; they always Depends-inject and accept
  whatever `get_graph_repository` returns.
- **`product_line_code` is mandatory** on `find_similar_nodes` and
  `get_cross_fmea_stats`. Advanced search and global statistics intersect
  the selected factory, accessible factories and product-line grants
  before querying. Pass `[]` for no results. Only a caller with unrestricted
  access and no factory selection can use `None`. For scoped graph API
  queries, Neo4j also checks live PostgreSQL document IDs and lines to
  exclude outdated projections after reassignment or deletion.
- **AP recomputation flows through the state machine.** Both
  implementations import `compute_ap` from
  `state_machines/fmea_state` so JSONB and Neo4j produce identical
  scores.
- **Similarity is the shared utility.** Both repositories call
  `utils.similarity.compute_similarity`; do not inline a second
  scoring function in either backend.
- **Empty graph is not an error.** `get_impact_chain` /
  `get_cause_chain` return `{"nodes": [], "edges": []}` when the
  document has no `graph_data` yet.
- **Neo4j driver is a singleton** managed by `neo4j_driver.py`;
  acquire sessions per request, do not cache them.

## Dependencies

- **Depends on:** `models/fmea` (FMEADocument), `schemas/change_impact`,
  `state_machines/fmea_state`, `utils/similarity`, `database`
  (`get_db`), `config` (settings). Third-party: `neo4j` async driver,
  `sqlalchemy.ext.asyncio`.
- **Depended on by:** `api/fmea.py`, `api/change_impact.py`,
  `api/graph.py`, `api/search.py`, plus
  `services/graph_projection_service` (writes the projection that
  Neo4jRepository reads) and `cli/graph_rebuild` (full rebuild).

## Structured characteristics (2026-11-03)

JSONB remains authoritative: Function.characteristics is an optional embedded collection, not a new graph node or structural edge type. Missing/null legacy collections stay absent; explicit [] is confirmed empty and never falls back to legacy Function fields. Product/process kind and CC/SC classification are independent.

`services/fmea_characteristics.validate_characteristics` validates actual unique HAS_FUNCTION ownership: PFMEA ProcessStep product / ProcessWorkElement process (same-step product references); DFMEA System/Subsystem/Component product even with shared Process*Function names. `services/graph_projection_service` serializes the collection for projection and hydration preserves it. This does not certify a live Neo4j deployment: pure projection tests are run separately because make check excludes that file. Projection/read does not migrate historical approved JSONB or snapshots.

## FMEA graph write limits

The update endpoint accepts a request of at most 3 MiB. The graph itself must
fit in 2 MiB of compact UTF-8 JSON, with at most 2,000 unique nodes, 5,000 edges
and 256 incident edge ends per node. IDs and field names are limited to 256
characters, individual text values to 8,192 characters, nested collections to
256 entries, nesting to 12 levels and the graph to 120,000 values. The same
graph checks cover service updates, BOM imports, rollback and projection.
Oversize historical graphs remain readable in PostgreSQL. Split or reduce
them before saving or projecting again. Never silently truncate them.

Step 6 indexes relationships in a single pass. Update audits keep counts and a
SHA-256 digest of the normalized graph (sorted keys, compact UTF-8 JSON).
The graph worker groups allowlisted labels and relationships into batches of
up to 250 rows, retaining the original edge index in a single transaction
with a 30-second timeout. Check the write and batching contracts with
`tests/fmea/test_graph_limits.py`, `tests/fmea/test_fmea_step6_gates.py`
and `tests/test_graph_projection.py`.
