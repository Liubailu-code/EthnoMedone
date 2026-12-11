"""Published, version-bound entity detail reads. All Cypher shapes are fixed."""
import json
from neo4j import unit_of_work
from app import graph
from app.read_context import resolve, InvalidContext

LABELS = {'herb': 'Herb', 'compound': 'Compound', 'target': 'Target'}


def entity(kind, identifier, *, context=None, profile_release_id=None):
    if kind not in LABELS:
        raise ValueError('Unknown entity type')
    label = LABELS[kind]

    @unit_of_work(timeout=10)
    def run(tx):
        pinned, snapshot = resolve(tx, context.dict() if hasattr(context, 'dict') else context)
        params = dict(core=pinned.core_release_id, identifier=identifier,
                      identity=pinned.identity_release_id, entity_type=label)
        record = tx.run(f'MATCH (n:{label} {{release_id:$core,id:$identifier}}) RETURN properties(n) AS item', params).single()
        if not record:
            return None
        version = tx.run("""OPTIONAL MATCH (s:ProfileState {id:$core}) WITH s
            MATCH (v:Snapshot {id:coalesce($requested,s.release_id),scope:'entity-profile',status:'published',core_release_id:$core})
            RETURN properties(v) AS item""", core=pinned.core_release_id, requested=profile_release_id).single()
        if profile_release_id and not version:
            raise InvalidContext('指定详情版本未发布或与核心版本不兼容。')
        profile = None
        if version:
            profile = tx.run('MATCH (n:EntityProfile {release_id:$release,id:$identifier}) RETURN properties(n) AS item',
                release=version['item']['id'], identifier=identifier).single()
        fields = json.loads(profile['item']['fields_json']) if profile else {}
        item = {**fields, **record['item']}
        collections = {}
        for key, node_label in [('aliases', 'Alias'), ('identifiers', 'Identifier')]:
            rows = [r.data() for r in tx.run(f'''MATCH (a:{node_label} {{release_id:$identity,entity_type:$entity_type,entity_id:$identifier}})
                RETURN a.raw AS value,a.namespace AS namespace,a.source_table AS source_table,
                    a.source_key AS source_key,a.source_sha256 AS source_sha256
                ORDER BY a.namespace,a.raw,a.id LIMIT 31''', params)] if pinned.identity_release_id else []
            total = tx.run(f'''MATCH (a:{node_label} {{release_id:$identity,entity_type:$entity_type,entity_id:$identifier}})
                RETURN count(a) AS total''', params).single()['total'] if pinned.identity_release_id else 0
            collections[key] = dict(items=rows[:30], total=total, truncated=total > 30)
        if kind == 'herb':
            counts = tx.run('''MATCH (:Herb {release_id:$core,id:$identifier})
                -[r:CONTAINS {release_id:$core}]->() RETURN count(r) AS compounds''', params).single().data()
        elif kind == 'compound':
            herbs = tx.run('''MATCH (:Compound {release_id:$core,id:$identifier})
                <-[r:CONTAINS {release_id:$core}]-() RETURN count(r) AS herbs''', params).single()['herbs']
            targets = tx.run('''MATCH (:Compound {release_id:$core,id:$identifier})
                -[r:HAS_TARGET_ASSOCIATION {release_id:$core}]->(t:Target {release_id:$core})
                RETURN count(r) AS associations,count(DISTINCT t) AS targets''', params).single().data()
            counts = dict(herbs=herbs, **targets)
        else:
            counts = tx.run('''MATCH (:Target {release_id:$core,id:$identifier})
                <-[r:HAS_TARGET_ASSOCIATION {release_id:$core}]-(c:Compound {release_id:$core})
                RETURN count(r) AS associations,count(DISTINCT c) AS compounds''', params).single().data()
        provenance = dict(available=profile is not None, release_id=version['item']['id'] if profile else None,
            source_table=profile['item']['source_table'] if profile else None,
            source_sha256=profile['item']['source_sha256'] if profile else None,
            scope='configured structured fields; original books, long literature passages and dosage instructions excluded')
        return dict(entity_type=kind, item=item, read_context=pinned.dict(), data_mode=snapshot.get('data_kind'),
            counts=counts, profile=provenance, **collections,
            limitation='A/B/C 是实体匹配信息；来源字段与数据库关联不代表临床疗效。缺失字段保持缺失。')

    with graph.session() as handle:
        return handle.execute_read(run)


def baseline(kind, identifier):
    """Explicit historical mode only; fixed SQL and bound IDs remain read-only."""
    from app import repository
    if kind == 'herb':
        item = repository.herb(identifier, 20)
        if not item:return None
        related = item.pop('compounds')
        counts = {'compounds':item['compound_count']}
    elif kind == 'compound':
        items=repository.records('SELECT * FROM compounds WHERE id=?',(identifier,))
        if not items:return None
        item=items[0]
        related=repository.records('SELECT h.* FROM herbs h JOIN herb_compound r ON h.id=r.herb_id WHERE r.compound_id=? ORDER BY h.id LIMIT 20',(identifier,))
        counts={'herbs':repository.records('SELECT count(*) AS total FROM herb_compound WHERE compound_id=?',(identifier,))[0]['total']}
    elif kind == 'target':
        items=repository.records('SELECT * FROM targets WHERE id=?',(identifier,))
        if not items:return None
        item=items[0];related=[];counts={}
    else:return None
    return dict(entity_type=kind,item=item,backend='sqlite-baseline',data_mode='historical-subset',read_context={},
        aliases={'items':[],'total':0,'truncated':False},identifiers={'items':[],'total':0,'truncated':False},
        profile={'available':False},counts=counts,related_items=related,
        limitation='显式历史SQLite子集；只展示该子集保存的字段。')
