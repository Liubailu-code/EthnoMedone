"""Source-preserving entity aliases/identifiers, separate from immutable core properties."""
import unicodedata
from neo4j import unit_of_work
from app import graph
from app.read_context import resolve


def normalize(value):
    return ' '.join(unicodedata.normalize('NFKC', value or '').split()).casefold()


EXACT = " UNION ".join("MATCH (n:"+label+" {release_id:$core,id:$query}) RETURN properties(n) AS item,'"+label+"' AS entity_type,'business_id' AS reason" for label in ('Herb','Compound','Target')) + """
    UNION
    MATCH (a:Alias {release_id:$identity,normalized:$normalized})-[:RESOLVES_TO]->(n {release_id:$core})
    RETURN properties(n) AS item,labels(n)[0] AS entity_type,a.kind AS reason
    UNION
    MATCH (a:Identifier {release_id:$identity,lookup:$normalized})-[:RESOLVES_TO]->(n {release_id:$core})
    RETURN properties(n) AS item,labels(n)[0] AS entity_type,a.namespace AS reason
    UNION
    MATCH (a:Identifier {release_id:$identity,normalized:$normalized})-[:RESOLVES_TO]->(n {release_id:$core})
    WHERE ($entity_type IS NULL OR a.entity_type=$entity_type)
      AND ((n:Target AND a.entity_type='Target' AND a.namespace ENDS WITH ':gene_symbol')
        OR (n:Compound AND a.entity_type='Compound'
            AND (a.namespace ENDS WITH ':cas_no' OR a.namespace ENDS WITH ':inchikey')))
    RETURN properties(n) AS item,a.entity_type AS entity_type,a.namespace AS reason"""
FUZZY = """MATCH (a:Alias {release_id:$identity}) WHERE a.normalized CONTAINS $normalized
    MATCH (a)-[:RESOLVES_TO]->(n {release_id:$core})
    WITH DISTINCT n ORDER BY n.id LIMIT $limit
    RETURN properties(n) AS item,labels(n)[0] AS entity_type,'fuzzy_candidate' AS reason"""


def search(query, limit=20, *, entity_type=None, context=None):
    if not 1 <= limit <= 100 or len(query)>300:
        raise ValueError('Invalid entity query budget')
    @unit_of_work(timeout=10)
    def run(tx):
        pinned, _ = resolve(tx, context.dict() if hasattr(context,'dict') else context)
        if not pinned.identity_release_id:
            raise graph.GraphUnavailable('实体解析数据尚未发布，请先导入别名与外部 ID。')
        params = dict(core=pinned.core_release_id, identity=pinned.identity_release_id,
            query=query.strip().upper(), normalized=normalize(query), limit=limit+1)
        # Labels are fixed; type filtering occurs before LIMIT, preserving ambiguity detection.
        query_text = 'CALL () { '+EXACT+' } WITH item,entity_type,collect(DISTINCT reason) AS reasons WHERE $entity_type IS NULL OR entity_type=$entity_type RETURN item,entity_type,reasons ORDER BY item.id LIMIT $limit'
        rows = [r.data() for r in tx.run(query_text,{**params,'entity_type':entity_type})] if query.strip() else []
        exact = bool(rows)
        if not rows and query.strip():
            fuzzy = FUZZY.replace('WITH DISTINCT n ORDER', 'WITH DISTINCT n WHERE $entity_type IS NULL OR $entity_type IN labels(n) ORDER')
            rows = [r.data() for r in tx.run(fuzzy,{**params,'entity_type':entity_type})]
        for row in rows:
            row['match_level'] = 'exact_candidate' if exact else 'fuzzy_candidate'
        return dict(read_context=pinned.dict(),release_id=pinned.core_release_id,items=rows[:limit],
            total=len(rows) if len(rows)<=limit else None,truncated=len(rows)>limit,
            resolution='unique_exact' if exact and len(rows)==1 else 'ambiguous' if exact else 'candidates' if rows else 'no_match')
    with graph.session() as handle:
        return handle.execute_read(run)
