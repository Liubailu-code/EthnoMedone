"""Read-only source evidence queries. IDs, release membership and budgets are bound."""
from neo4j import unit_of_work

from app import graph

RELATION_QUERY = """MATCH (a:Assertion {release_id:$release_id,id:$relation_id})
    MATCH (a)-[:SUBJECT]->(subject {release_id:$core_release_id})
    MATCH (a)-[:OBJECT]->(object {release_id:$core_release_id})
    MATCH (a)-[:FROM_RECORD]->(r:SourceRecord {release_id:$release_id})
    WHERE $after='' OR r.id>$after
    MATCH (r)-[:IN_RELEASE]->(s:SourceRelease {release_id:$release_id})
    OPTIONAL MATCH (o:ActivityObservation {release_id:$release_id})-[:FROM_RECORD]->(r)
    RETURN properties(a) AS assertion,properties(r) AS record,properties(s) AS source_release,
        properties(o) AS observation,subject.id AS subject_id,subject.name AS subject_name,
        object.id AS object_id,object.name AS object_name
    ORDER BY r.id LIMIT $limit"""
RECORD_QUERY = """MATCH (r:SourceRecord {release_id:$release_id,id:$record_id})
    MATCH (a:Assertion {release_id:$release_id})-[:FROM_RECORD]->(r)
    MATCH (a)-[:SUBJECT]->(subject {release_id:$core_release_id})
    MATCH (a)-[:OBJECT]->(object {release_id:$core_release_id})
    MATCH (r)-[:IN_RELEASE]->(s:SourceRelease {release_id:$release_id})
    OPTIONAL MATCH (o:ActivityObservation {release_id:$release_id})-[:FROM_RECORD]->(r)
    RETURN properties(a) AS assertion,properties(r) AS record,properties(s) AS source_release,
        properties(o) AS observation,subject.id AS subject_id,subject.name AS subject_name,
        object.id AS object_id,object.name AS object_name LIMIT 1"""

_REPRESENTATIVES = ("UNWIND $ids AS rid CALL (rid) { "
                    + RELATION_QUERY.replace("$relation_id", "rid")
                    + " } RETURN rid,assertion,record,source_release,observation,subject_id,subject_name,object_id,object_name")


def representative_records(tx, relation_ids, *, core_release_id, evidence_release_id):
    return [row.data() for row in tx.run(
        _REPRESENTATIVES, ids=list(dict.fromkeys(relation_ids)), core_release_id=core_release_id,
        release_id=evidence_release_id, after="", limit=1,
    )]


def relation(relation_id, *, core_release_id=None, evidence_release_id=None, context=None, after="", limit=20):
    from app.read_context import resolve
    if not 1 <= limit <= 100:
        raise ValueError('Evidence limit must be between 1 and 100')
    @unit_of_work(timeout=10)
    def run(tx):
        requested = context.dict() if hasattr(context, 'dict') else (context or {
            'core_release_id':core_release_id,'evidence_release_id':evidence_release_id})
        pinned, _ = resolve(tx, requested, require_evidence=True)
        records = [r.data() for r in tx.run(RELATION_QUERY, dict(release_id=pinned.evidence_release_id,
            core_release_id=pinned.core_release_id,relation_id=relation_id,after=after,limit=limit+1))]
        return dict(core_release_id=pinned.core_release_id,release_id=pinned.evidence_release_id,
            read_context=pinned.dict(),items=records[:limit],truncated=len(records)>limit,
            next_cursor=records[limit-1]['record']['id'] if len(records)>limit else None,
            limitation='accepted 是关系导入状态；CSV 定位不是原始实验认证，聚合活性不等于单次实验。')
    with graph.session() as handle:
        return handle.execute_read(run)


def record(record_id, release_id):
    @unit_of_work(timeout=10)
    def run(tx):
        version = tx.run("""MATCH (s:Snapshot {id:$id,status:'published',scope:'source-evidence'})
            RETURN s.core_release_id AS core_release_id""", id=release_id).single()
        if not version:
            return None
        result = tx.run(RECORD_QUERY, dict(release_id=release_id,
            core_release_id=version["core_release_id"], record_id=record_id)).single()
        return {"release_id": release_id, "core_release_id": version["core_release_id"], **result.data()} if result else None
    with graph.session() as handle:
        return handle.execute_read(run)
