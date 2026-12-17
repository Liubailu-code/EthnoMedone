"""Bounded, named Cypher reads. No user/model-provided query execution API."""
import json
from app.settings import Settings, env_flag, env_text
from contextlib import contextmanager
from functools import lru_cache

from neo4j import GraphDatabase, READ_ACCESS, unit_of_work
from neo4j.exceptions import Neo4jError, ServiceUnavailable, SessionExpired

_opened = []


class GraphUnavailable(RuntimeError):
    pass


@lru_cache(maxsize=2)
def _driver(uri: str, user: str, password: str):
    handle = GraphDatabase.driver(uri, auth=(user, password), max_connection_pool_size=8,
        connection_timeout=5, connection_acquisition_timeout=5, max_transaction_retry_time=5)
    _opened.append(handle)
    return handle


def driver():
    password = env_text("NEO4J_PASSWORD")
    if not password:
        raise GraphUnavailable("请配置 NEO4J_PASSWORD 并导入/发布核心图。")
    return _driver(Settings.from_env().neo4j_uri,
                   env_text("NEO4J_USER", "neo4j"), password)


def close():
    # Cache holds at most two credentials; normal app lifecycle uses one driver.
    for handle in _opened:
        handle.close()
    _opened.clear()
    _driver.cache_clear()


@contextmanager
def session():
    try:
        with driver().session(database=env_text("NEO4J_DATABASE", "neo4j"),
                              default_access_mode=READ_ACCESS, fetch_size=1000) as handle:
            yield handle
    except (Neo4jError, ServiceUnavailable, SessionExpired, OSError) as exc:
        raise GraphUnavailable("Neo4j 不可用或查询未完成；请核查本地服务与已发布版本。") from exc


QUERIES = {
    "search": """MATCH (h:Herb {release_id:$release_id})
        WHERE h.id=$query OR toLower(coalesce(h.name,'')) CONTAINS toLower($query)
            OR toLower(coalesce(h.latin_name,'')) CONTAINS toLower($query)
        RETURN properties(h) AS item
        ORDER BY CASE WHEN h.id=$query OR h.name=$query
            OR toLower(coalesce(h.latin_name,''))=toLower($query) THEN 0 ELSE 1 END,h.id LIMIT $limit""",
    "compounds": """MATCH (h:Herb {release_id:$release_id,id:$herb_id})
        -[r:CONTAINS {release_id:$release_id}]->(c:Compound {release_id:$release_id})
        WHERE $after='' OR c.id>$after
        RETURN properties(c) AS item,r.id AS relation_id,r.sources AS sources
        ORDER BY c.id LIMIT $limit""",
    "compare": """MATCH (a:Herb {release_id:$release_id,id:$first_id})
        -[:CONTAINS {release_id:$release_id}]->(c:Compound {release_id:$release_id})
        <-[:CONTAINS {release_id:$release_id}]-(b:Herb {release_id:$release_id,id:$second_id})
        RETURN c.id AS id,c.name AS name ORDER BY c.id""",
    "reverse_compound": """MATCH (c:Compound {release_id:$release_id,id:$compound_id})
        <-[r:CONTAINS {release_id:$release_id}]-(h:Herb {release_id:$release_id})
        WHERE $after='' OR h.id>$after
        RETURN properties(h) AS item,r.id AS relation_id,r.sources AS sources
        ORDER BY h.id LIMIT $limit""",
    "paths": """MATCH (h:Herb {release_id:$release_id,id:$herb_id})
        -[hc:CONTAINS {release_id:$release_id}]->(c:Compound {release_id:$release_id})
        -[ct:HAS_TARGET_ASSOCIATION {release_id:$release_id}]->(t:Target {release_id:$release_id})
        RETURN h.id AS herb_id,c.id AS compound_id,t.id AS target_id,
            t.name AS target_name,t.gene_symbol AS gene_symbol,
            hc.id AS hc_relation_id,properties(ct) AS association
        LIMIT $limit""",
}



# Keep the complete comparison query for import fingerprint validation only.
QUERIES['compare_page'] = QUERIES['compare'].replace('RETURN c.id AS id', "WITH c WHERE $after='' OR c.id>$after RETURN c.id AS id") + ' LIMIT $limit'
QUERIES['compare_count'] = QUERIES['compare'].split('RETURN')[0] + 'RETURN count(c) AS total'
QUERIES['herb'] = "MATCH (h:Herb {release_id:$release_id,id:$herb_id}) RETURN properties(h) AS item"
QUERIES['herb_ids'] = """UNWIND $ids AS id
    MATCH (h:Herb {release_id:$release_id,id:id})
    RETURN h.id AS id ORDER BY id LIMIT $limit"""
QUERIES['compounds_count'] = QUERIES['compounds'].split('WHERE')[0] + ' RETURN count(r) AS total'
QUERIES['reverse_compound_count'] = QUERIES['reverse_compound'].split('WHERE')[0] + ' RETURN count(r) AS total'
QUERIES['paths'] = """MATCH (h:Herb {release_id:$release_id,id:$herb_id})
    -[hc:CONTAINS {release_id:$release_id}]->(c:Compound {release_id:$release_id})
    -[ct:HAS_TARGET_ASSOCIATION {release_id:$release_id}]->(t:Target {release_id:$release_id})
    WHERE ($source='' OR ct.source=$source) AND
        ($after='' OR c.id+'|'+t.id+'|'+ct.id>$after)
    RETURN h.id AS herb_id,c.id AS compound_id,c.name AS compound_name,t.id AS target_id,
        t.name AS target_name,t.gene_symbol AS gene_symbol,hc.id AS hc_relation_id,
        properties(ct) AS association,c.id+'|'+t.id+'|'+ct.id AS cursor
    ORDER BY c.id,t.id,ct.id LIMIT $limit"""
QUERIES['reverse_target'] = """MATCH (t:Target {release_id:$release_id,id:$target_id})
    <-[ct:HAS_TARGET_ASSOCIATION {release_id:$release_id}]-(c:Compound {release_id:$release_id})
    <-[hc:CONTAINS {release_id:$release_id}]-(h:Herb {release_id:$release_id})
    WHERE ($source='' OR ct.source=$source) AND ($after='' OR c.id+'|'+h.id+'|'+ct.id>$after)
    RETURN h.id AS herb_id,h.name AS herb_name,c.id AS compound_id,c.name AS compound_name,
        t.id AS target_id,t.name AS target_name,t.gene_symbol AS gene_symbol,
        hc.id AS hc_relation_id,properties(ct) AS association,c.id+'|'+h.id+'|'+ct.id AS cursor
    ORDER BY c.id,h.id,ct.id LIMIT $limit"""
for _name in ('paths','reverse_target'):
    QUERIES[_name+'_count'] = QUERIES[_name].split('WHERE')[0] + "WHERE $source='' OR ct.source=$source RETURN count(*) AS total,count(DISTINCT t.id) AS distinct_targets"


QUERIES['compound_targets'] = """MATCH (c:Compound {release_id:$release_id,id:$compound_id})
    -[ct:HAS_TARGET_ASSOCIATION {release_id:$release_id}]->(t:Target {release_id:$release_id})
    WHERE $after='' OR t.id+'|'+ct.id>$after
    RETURN properties(t) AS item,properties(ct) AS association,t.id+'|'+ct.id AS cursor
    ORDER BY t.id,ct.id LIMIT $limit"""
QUERIES['compound_targets_count'] = QUERIES['compound_targets'].split('WHERE')[0] + ' RETURN count(ct) AS total'

def read(name: str, *, context=None, **parameters) -> dict:
    from app.read_context import resolve
    if name not in QUERIES or name.endswith('_count') or name == 'compare_page':
        raise ValueError('Cypher query is not allowlisted')
    limit = parameters.get('limit', 20)
    if not 1 <= limit <= 100:
        raise ValueError('limit must be between 1 and 100')
    @unit_of_work(timeout=10)
    def run(tx):
        pinned, _ = resolve(tx, context.dict() if hasattr(context, 'dict') else context)
        params = {'after':'', 'source':'', **parameters, 'release_id':pinned.core_release_id, 'limit':limit+1}
        query = QUERIES['compare_page' if name == 'compare' else name]
        rows = [r.data() for r in tx.run(query, params)]
        total = None
        extra = {}
        if name+'_count' in QUERIES:
            counted = tx.run(QUERIES[name+'_count'], params).single()
            total = counted['total']
            if name in ('paths','reverse_target'):
                extra = {'distinct_targets':counted['distinct_targets'], 'total_definition':'association_paths'}
        truncated = len(rows)>limit
        rows = rows[:limit]
        cursor = None
        if truncated:
            last = rows[-1]
            cursor = last.get('cursor') or (last.get('item') or last).get('id')
        return {'release_id':pinned.core_release_id,'read_context':pinned.dict(), 'items':rows,
                'total':total,'truncated':truncated,'next_cursor':cursor, **extra}
    with session() as handle:
        return handle.execute_read(run)


REQUIRED_INDEXES = frozenset({
    'snapshot_id','graph_state_id','herb_release_id','compound_release_id','target_release_id',
    'contains_release_id','has_target_association_release_id','evidence_state_id',
    'assertion_release_id','sourcerecord_release_id','sourcerelease_release_id','activityobservation_release_id',
    'alias_key','alias_normalized','identifier_key','identifier_lookup','identifier_normalized','identity_state_id'})


def index_readiness(indexes):
    present={r['name'] for r in indexes}
    missing=sorted(REQUIRED_INDEXES-present)
    return not missing and all(r['state']=='ONLINE' for r in indexes if r['name'] in REQUIRED_INDEXES), missing


_EMBEDDING_COVERAGE = """MATCH (e:ChunkEmbedding {release_id:$id})
    WHERE e.model_revision IS NOT NULL AND e.dimensions > 0
    WITH e.model_revision AS model, e.dimensions AS dimensions, count(e) AS total
    WHERE total=$chunks
    RETURN count(*) > 0 AS complete"""


def _text_status(handle, core, indexes):
    """Check optional retrieval separately so a failure never masks core readiness."""
    from app.text_indexes import FULLTEXT, VECTOR
    from app.text_release import resolve_text

    online = {row["name"] for row in indexes if row["state"] == "ONLINE"}
    configured = env_flag("ETHNOMED_TEXT_RETRIEVAL")
    sharing = env_flag("ETHNOMED_AGENT_TEXT_SHARING")
    details = {"configured": configured, "published": False, "text_release_id": None,
               "fulltext_index_online": FULLTEXT in online, "vector_index_online": VECTOR in online,
               "embeddings_ready": False, "sharing_configured": sharing, "sharing_allowed": False}

    if not any(row["name"] in {"text_state_id", FULLTEXT, VECTOR} for row in indexes):
        return details, {"text": False, "vector": False}

    @unit_of_work(timeout=2)
    def probe(tx):
        snapshot = resolve_text(tx, core)
        if not snapshot:
            return None, False
        release = snapshot["id"]
        if VECTOR not in online:
            return release, False
        chunks = json.loads(snapshot["counts_json"])["chunks"]
        complete = chunks > 0 and tx.run(_EMBEDDING_COVERAGE, id=release, chunks=chunks).single()["complete"]
        return release, complete

    try:
        release, embeddings = handle.execute_read(probe)
    except (Neo4jError, ServiceUnavailable, SessionExpired, OSError, KeyError, TypeError, ValueError):
        details.update(published=None, probe_failed=True)
        return details, {"text": False, "vector": False}
    available = bool(configured and release and FULLTEXT in online)
    details.update(published=bool(release), text_release_id=release,
                   embeddings_ready=embeddings, sharing_allowed=available and sharing)
    return details, {"text": available, "vector": bool(configured and embeddings)}


def status() -> dict:
    from app.read_context import resolve
    @unit_of_work(timeout=5)
    def run(tx):
        pinned, snapshot = resolve(tx)
        extensions = {}
        for field in ('evidence_release_id','identity_release_id'):
            identifier = getattr(pinned, field)
            row = tx.run('MATCH (v:Snapshot {id:$id}) RETURN properties(v) AS item', id=identifier).single() if identifier else None
            extensions[field] = row['item'] if row else None
        indexes = [r.data() for r in tx.run('SHOW INDEXES YIELD name,state RETURN name,state')]
        indexes_ready, missing_indexes = index_readiness(indexes)
        ready = bool(pinned.evidence_release_id and pinned.identity_release_id and indexes_ready)
        return {'backend':'neo4j','status':'ready' if ready else 'degraded','ready':ready,
            'data_mode':snapshot.get('data_kind'),'snapshot':snapshot,'read_context':pinned.dict(),
            'evidence_snapshot':extensions['evidence_release_id'],'identity_snapshot':extensions['identity_release_id'],
            'indexes_ready':indexes_ready,'missing_indexes':missing_indexes,'indexes':indexes,
            'capabilities':{'core_graph':True,'source_ledger':bool(pinned.evidence_release_id),
                'entity_resolution':bool(pinned.identity_release_id)}}
    with session() as handle:
        result = handle.execute_read(run)
        details, capabilities = _text_status(handle, result['read_context']['core_release_id'], result['indexes'])
        result['text_retrieval'] = details
        result['capabilities'].update(capabilities)
        return result
