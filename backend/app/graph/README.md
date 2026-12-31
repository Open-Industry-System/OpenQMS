# graph/

## Responsibility

The authoritative FMEA graph lives in `fmea_documents.graph_data`.
The optional graph sync worker maintains a Neo4j projection.
Both readers implement `FMEAGraphRepository`. Operations are AIAG-VDA aware:
impact / cause chains, similar-node search across FMEAs, change-impact
analysis with AP (Action Priority) recomputation.

## File Organisation

- **`repository.py`** — `FMEAGraphRepository` ABC. The contract:
  `get_impact_chain`, `get_cause_chain`, `find_similar_nodes`,
  `find_similar_nodes_advanced`, `get_cross_fmea_stats`,
  `get_global_stats`, `analyze_change_impact`.
- **`jsonb_repository.py`** — `JSONBRepository` reads `graph_data`
  directly from PostgreSQL and traverses with BFS in Python.
  `GRAPH_REPOSITORY=postgres` disables graph events, the worker and
  rebuild operations. `jsonb` (default) keeps graph events enabled for
  existing installations. A Neo4j failure does not switch readers.
  See the [deployment and recovery guide](../../../docs/deployment.md#postgresql-单存储模式).
- **`neo4j_repository.py`** — `Neo4jRepository` issues Cypher against
  the projection. Requires the graph sync worker to have caught up.
- **`chain.py`** indexes edges once and expands each reachable node at
  most once. JSONB preserves parallel edges and full reachability. Neo4j
  reads only the selected document with a five-second transaction timeout,
  keeps its three-hop horizon and returns distinct edge triples. Both
  readers reject documents above 2,000 nodes or 5,000 edges with HTTP 422
  instead of returning a truncated chain.
- **`similarity.py`** shares admission across impact and cause chains,
  keyword and advanced similarity requests, and scoped and global statistics. Per user, one query may run at a time with 20 per
  minute. Per tenant, two queries may run at a time with 100 per minute.
  The query deadline is five seconds (HTTP 503). Ranking runs off-thread.
  Advanced search accepts 1–256 characters and supported projection node types.
  Both backends fetch one extra row to detect overflow and refuse partial
  rankings above 2,000 candidates. Narrow the scope on HTTP 422. Retry
  HTTP 429 only after the indicated delay. Recommendations may continue
  without graph suggestions if the graph budget is unavailable.
- **`change_impact.py`** — both repositories use the same bounded
  breadth-first traversal and `GraphRisk` simulation. Neo4j supplies
  the five-hop neighbourhood within one document, preserving edge order.
  The traversal follows the allowed directions for each rating and
  records a shortest path including the start. Scoring, persistence and
  audit remain in `services/change_impact_service.py`.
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
- **Risk statistics** use `utils/fmea_graph` and the existing AP matrix.
  Take the maximum resolved severity across all effects. Keep each
  cause with its own first detection control, falling back to the mode
  control only when that cause has none. Rank the resulting rows by RPN.
  Both repositories use `repository.risk_statistics` for the summary.
- **Existing Neo4j projections require a rebuild** before serving these
  statistics. The worker stores the resolved `risk_severity` on each
  effect without copying assessment evidence. Legacy projections lack
  the decisions needed to distinguish pending and exempt ratings.
  See the [rebuild instructions](../../../docs/modules/knowledge-graph.md).
- **PostgreSQL search** expands JSONB nodes and returns only the fields
  needed for the requested node type. Keyword search includes drafts.
  Keyword search applies the 2,000-candidate ceiling before matching,
  even for misses. SQL uses a literal substring comparison with the C
  collation for ASCII. A bounded Python `lower()` comparison preserves
  Unicode behavior across locales, including final sigma and combining dots.
  Similarity search scores all approved candidates in scope before
  truncation, then loads product line names for the selected rows.
  Equal scores have no guaranteed order across documents.
- **Statistics** reject scopes above 256 documents, 20,000 nodes,
  50,000 edges or 2,000 failure modes. PostgreSQL checks the counts and
  8 MiB JSONB text budget in the same statement that fetches the graphs.
  Risk calculations run off the event loop. Neo4j limits rows before
  grouping, then bounds mode and degree expansion in the risk query.
  Scoped reads check the current PostgreSQL document/line pairs. Both
  readers apply database timeouts to keyword searches and statistics.
  Regression coverage lives in `tests/test_graph_api.py`,
  `tests/test_graph_document_scope.py` and `tests/test_graph_repository_advanced.py`.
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

`services/fmea_characteristics.validate_characteristics` validates actual unique HAS_FUNCTION ownership: PFMEA ProcessStep product / ProcessWorkElement process (same-step product references); DFMEA System/Subsystem/Component product even with shared Process*Function names. `services/graph_projection_service` serializes the collection for projection and hydration preserves it. Backend checks include pure projection tests. Live Neo4j requires separate verification. Projection/read does not migrate historical approved JSONB or snapshots.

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
