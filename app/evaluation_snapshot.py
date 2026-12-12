"""Metadata-only checks for frozen evaluation releases."""

import json

from app.text_indexes import index_status
from app.text_release import resolve_text, text_chunk_budget

_CHUNKS = """MATCH (c:Chunk {release_id:$release})-[:FROM_DOCUMENT]->(d:Document {release_id:$release})
    WHERE c.review_status='approved' AND c.safety_class='research' AND d.review_status='approved'
    OPTIONAL MATCH (e:ChunkEmbedding {release_id:$release,model_revision:$model,chunk_id:c.id})
    RETURN c.id AS id,c.content_hash AS hash,c:PublishedTextChunk AS indexed,
        e.content_hash AS embedding_hash,e.dimensions AS dimensions,size(e.embedding) AS vector_size
    LIMIT $bound"""
_ENTITIES = """UNWIND $ids AS id
    CALL (id) {
        MATCH (n:Herb {release_id:$core,id:id}) RETURN n.id AS known
        UNION ALL
        MATCH (n:Compound {release_id:$core,id:id}) RETURN n.id AS known
        UNION ALL
        MATCH (n:Target {release_id:$core,id:id}) RETURN n.id AS known
    }
    RETURN known"""
_RECORDS = """UNWIND $ids AS id
    MATCH (r:SourceRecord {release_id:$evidence,id:id})-[:IN_RELEASE]->(src:SourceRelease {release_id:$evidence})
    MATCH (a:Assertion {release_id:$evidence,id:r.assertion_id})-[:FROM_RECORD]->(r)
    MATCH (a)-[:SUBJECT]->(subject {release_id:$core,id:a.subject_id})
    MATCH (a)-[:OBJECT]->(object {release_id:$core,id:a.object_id})
    WHERE src.id=r.source_release_id AND (
        (a.predicate='CONTAINS' AND subject:Herb AND object:Compound AND EXISTS {
            MATCH (subject)-[:CONTAINS {release_id:$core,id:a.relation_id}]->(object)
        }) OR
        (a.predicate='HAS_TARGET_ASSOCIATION' AND subject:Compound AND object:Target AND EXISTS {
            MATCH (subject)-[:HAS_TARGET_ASSOCIATION {release_id:$core,id:a.relation_id}]->(object)
        }))
    RETURN DISTINCT r.id AS known"""


def known_entities(tx, core_release_id, ids):
    return {row["known"] for row in tx.run(_ENTITIES, ids=sorted(ids), core=core_release_id)} if ids else set()


def known_source_records(tx, context, ids):
    return {row["known"] for row in tx.run(_RECORDS, ids=sorted(ids), core=context.core_release_id,
                                          evidence=context.evidence_release_id)} if ids else set()


def check_text_snapshot(tx, *, core, release, model, dimensions=None):
    snapshot = resolve_text(tx, core, release)
    states = index_status(tx)
    if set(states.values()) != {"ONLINE"}:
        raise ValueError("text and vector indexes must be online")
    scope_limit = text_chunk_budget()
    rows = list(tx.run(_CHUNKS, release=release, model=model, bound=scope_limit + 1))
    chunks = {row["id"] for row in rows}
    if (not chunks or len(rows) != len(chunks) or len(chunks) > scope_limit
            or len(chunks) != json.loads(snapshot["counts_json"])["chunks"]):
        raise ValueError("approved chunk count does not match the text snapshot or retrieval budget")
    if any(not row["indexed"] for row in rows):
        raise ValueError("approved text release needs full-text backfill")
    if dimensions is None:
        dimensions = rows[0]["dimensions"]
    if (type(dimensions) is not int or not 1 <= dimensions <= 4096
            or any(not row["hash"] or row["embedding_hash"] != row["hash"] or row["dimensions"] != dimensions
                   or row["vector_size"] != dimensions for row in rows)):
        raise ValueError("approved chunks are missing matching model vectors or content hashes")
    return chunks, {"projection_sha256": snapshot["projection_sha256"], "text_release_id": release,
                    "approved_chunks": len(chunks), "model_revision": model,
                    "embedding_dimensions": dimensions, "indexes": states}
