"""Bind vector and full-text hits to the current FMEA graph, even during outbox lag."""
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


async def replace_snapshot(db, ids, expected):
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
    """), {"ids": ids})
