"""Bind vector and full-text hits to the current FMEA graph, even during outbox lag."""
import json

from sqlalchemy import text

# Keep indexing and read-time reconstruction identical. Empty fields are omitted.
NODE_TEXT = """concat_ws(' ', nullif(node->>'name', ''), nullif(node->>'description', ''),
                         nullif(node->>'requirement', ''), nullif(node->>'specification', ''))"""
NODES = """jsonb_array_elements(CASE WHEN jsonb_typeof(f.graph_data->'nodes') = 'array'
           THEN f.graph_data->'nodes' ELSE '[]'::jsonb END)"""

# All callers use the fixed alias de. No dynamic identifiers or user text.
CURRENT_FMEA = f"""EXISTS (
    SELECT 1 FROM fmea_documents f
    JOIN product_lines pl ON pl.code = f.product_line_code AND pl.factory_id = f.factory_id AND pl.is_active
    CROSS JOIN LATERAL {NODES} AS n(node)
    WHERE f.fmea_id = de.entity_id AND f.factory_id = de.factory_id
      AND f.product_line_code = de.product_line_code
      AND de.entity_field = 'name' AND node->>'id' = de.node_id
      AND de.chunk_text = {NODE_TEXT}
      AND de.metadata = jsonb_build_object('document_no', f.document_no,
                            'node_type', node->>'type', 'source_version', f.lock_version)
)"""


async def snapshot(db, ids):
    if not ids:
        return []
    rows = await db.execute(text(f"""
        SELECT 'fmea_node' AS entity_type, f.fmea_id AS entity_id, node->>'id' AS node_id,
               'name' AS entity_field, {NODE_TEXT} AS chunk_text,
               f.product_line_code, f.factory_id,
               jsonb_build_object('document_no', f.document_no, 'node_type', node->>'type',
                                  'source_version', f.lock_version) AS metadata
        FROM fmea_documents f CROSS JOIN LATERAL {NODES} WITH ORDINALITY AS n(node, pos)
        WHERE f.fmea_id = ANY(:ids) AND nullif(node->>'id','') IS NOT NULL
        ORDER BY f.fmea_id, pos
    """), {"ids": ids})
    return [dict(row) for row in rows.mappings() if row["chunk_text"].strip()]


async def embedding_slice(db, doc_id, expected, model_name):
    """Reuse only the same scoped node, input, model and metadata (except revision)."""
    rows = await db.execute(text("""
        SELECT id, node_id, chunk_text, product_line_code, factory_id, metadata
        FROM document_embeddings
        WHERE entity_type = 'fmea_node' AND entity_id = :doc_id AND entity_field = 'name'
          AND chunk_index = 0 AND embedding_model = :model AND node_id IS NOT NULL
    """), {"doc_id": doc_id, "model": model_name})
    existing = {row["node_id"]: row for row in rows.mappings()}
    keep, pending = [], []
    for chunk in expected:
        old = existing.get(chunk["node_id"])
        if (old and all(old[k] == chunk[k] for k in ("chunk_text", "factory_id", "product_line_code"))
                and isinstance(old["metadata"], dict)
                and dict(old["metadata"], source_version=chunk["metadata"]["source_version"]) == chunk["metadata"]):
            keep.append(old["id"])
        else:
            pending.append(chunk)

    # Leave room for the SDK envelope under the relay's 512 KiB wire limit.
    size = 0
    selected = []
    for chunk in pending[:32]:
        size += len(json.dumps(chunk["chunk_text"], ensure_ascii=False).encode()) + 1
        if size > 480 * 1024:
            if not selected:
                raise ValueError("Embedding input exceeds request budget")
            break
        selected.append(chunk)
    return keep, selected, len(selected) < len(pending)


async def replace_snapshot(db, ids, expected, keep=(), *, publish=True):
    """Serialize replacement with source edits, including deletion of the last node."""
    if not ids:
        return
    await db.execute(text("""
        SELECT fmea_id FROM fmea_documents WHERE fmea_id = ANY(:ids) ORDER BY fmea_id FOR UPDATE
    """), {"ids": ids})
    if await snapshot(db, ids) != expected:
        raise PermissionError("SourceUnavailable")
    await db.execute(text("""
        DELETE FROM document_embeddings WHERE entity_type = 'fmea_node' AND entity_id = ANY(:ids)
          AND NOT (id = ANY(:keep))
    """), {"ids": ids, "keep": list(keep)})
    if publish and keep:
        # Earlier slices have a null source_version and remain invisible until
        # the final slice is published under the parent lock in this transaction.
        result = await db.execute(text("""
            UPDATE document_embeddings
            SET metadata = jsonb_set(metadata, '{source_version}', to_jsonb(CAST(:version AS integer)))
            WHERE id = ANY(:keep)
        """), {"version": expected[0]["metadata"]["source_version"], "keep": keep})
        if result.rowcount != len(keep):
            raise PermissionError("SourceUnavailable")
