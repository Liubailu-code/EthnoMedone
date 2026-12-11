"""Read-only source export plus audited, immutable identity-extension publication."""
import logging
import json
import hashlib
import uuid
from pathlib import Path
from app import graph
from app.entity_resolution import normalize
from app.graph_bundle import DEFAULT_SOURCE, file_hash, source_connection, canonical, add_record_hash
from app.evidence_bundle import Writer

logger = logging.getLogger(__name__)


def build(source, output, *, synthetic=False):
    source=Path(source).resolve(strict=True); output=Path(output).resolve()
    if (not synthetic and source!=DEFAULT_SOURCE.resolve()) or (synthetic and source==DEFAULT_SOURCE.resolve()):
        raise ValueError('Use the configured source or explicitly synthetic source')
    if source.is_relative_to(output) or (not synthetic and output.is_relative_to(source.parent)):
        raise ValueError('Output must be separate from source')
    digest=file_hash(source); core='core-'+digest[:24]
    output.mkdir(parents=True,exist_ok=False)
    rejected=0; distribution={}
    writers={k:Writer(output,k) for k in ('aliases','identifiers')}
    def emit(kind, entity_type, entity_id, raw, namespace, locator):
        nonlocal rejected
        norm=normalize(str(raw) if raw is not None else '')
        if not norm or len(norm)>300:
            rejected+=1; return
        row=dict(entity_type=entity_type,entity_id=entity_id,raw=str(raw),normalized=norm,namespace=namespace,
            source_table=locator['table'],source_key=json.dumps(locator,ensure_ascii=False,sort_keys=True),source_sha256=digest)
        if kind=='aliases': row['kind']=namespace
        else: row['lookup']=normalize(namespace+':'+str(raw))
        row['id']=hashlib.sha256(canonical(row)).hexdigest()
        writers[kind].write(row)
        distribution[namespace]=distribution.get(namespace,0)+1
    try:
        with source_connection(source) as db:
            for label,table,idcol,namecol in [('Herb','herbs','herb_id','cn_name'),('Compound','compounds','compound_id','preferred_name'),('Target','targets','target_id','preferred_name')]:
                where=' WHERE target_id IN (SELECT target_id FROM compound_target)' if label=='Target' else ''
                for raw in db.execute('SELECT * FROM '+table+where+' ORDER BY '+idcol):
                    r=dict(raw); loc={'table':table,'id':r[idcol]}
                    emit('aliases',label,r[idcol],r[namecol],'main_name',loc)
                    if label=='Herb': emit('aliases',label,r[idcol],r.get('latin_name'),'latin_name',loc)
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'herb_synonyms' in tables:
                for r in db.execute('SELECT DISTINCT herb_id,synonym,synonym_type FROM herb_synonyms ORDER BY herb_id,synonym,synonym_type'):
                    emit('aliases','Herb',r[0],r[1],r[2] or 'unspecified_alias',{'table':'herb_synonyms','herb_id':r[0],'synonym':r[1],'synonym_type':r[2]})
            for label,table,idcol,fields in [('Compound','compound_identifiers','compound_id',['source_comp_id','inchikey','pubchem_cid','cas_no']),('Target','target_identifiers','target_id',['source_target_id','uniprot_id','gene_symbol'])]:
                if table not in tables: continue
                where=' WHERE target_id IN (SELECT target_id FROM compound_target)' if label=='Target' else ''
                seen=set()
                for raw in db.execute('SELECT * FROM '+table+where+' ORDER BY '+idcol+',source_db'):
                    r=dict(raw)
                    for field in fields:
                        value=r.get(field)
                        key=(r[idcol],r['source_db'],field,str(value))
                        if key in seen: continue
                        seen.add(key)
                        emit('identifiers',label,r[idcol],value,r['source_db']+':'+field,{'table':table,'id':r[idcol],'source_db':r['source_db'],'source_id':r.get('source_comp_id',r.get('source_target_id')),'field':field})
        files={k:w.finish() for k,w in writers.items()}
    except BaseException:
        for w in writers.values(): w.stream.close()
        raise
    if file_hash(source)!=digest: raise ValueError('Source changed during export')
    manifest=dict(format='ethnomedone-identity-v1',core_release_id=core,source_sha256=digest,
        release_id='identity-'+hashlib.sha256(canonical(files)).hexdigest()[:32],files=files,
        data_kind='synthetic' if synthetic else 'private-research-core',rejected_empty_or_long=rejected,namespaces=distribution)
    (output/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
    return manifest


def import_bundle(bundle):
    from neo4j import unit_of_work
    bundle=Path(bundle); m=json.loads((bundle/'manifest.json').read_text(encoding='utf-8'))
    if m['format']!='ethnomedone-identity-v1' or set(m['files'])!={'aliases','identifiers'}: raise ValueError('Invalid identity bundle')
    for kind,info in m['files'].items():
        if info['name']!=kind+'.jsonl' or file_hash(bundle/info['name'])!=info['sha256']: raise ValueError('Identity bundle hash mismatch')
    token=uuid.uuid4().hex
    with graph.session() as h:
        for label in ('Alias','Identifier'):
            for ddl in [f'CREATE CONSTRAINT {label.lower()}_key IF NOT EXISTS FOR (n:{label}) REQUIRE (n.release_id,n.id) IS UNIQUE',
                        f'CREATE INDEX {label.lower()}_normalized IF NOT EXISTS FOR (n:{label}) ON (n.release_id,n.normalized)']:
                h.execute_write(lambda tx,q:tx.run(q).consume(),ddl)
        h.execute_write(lambda tx:tx.run('CREATE INDEX identifier_lookup IF NOT EXISTS FOR (n:Identifier) ON (n.release_id,n.lookup)').consume())
        h.execute_write(lambda tx:tx.run('CREATE CONSTRAINT identity_state_id IF NOT EXISTS FOR (n:IdentityState) REQUIRE n.id IS UNIQUE').consume())
        h.run('CALL db.awaitIndexes(120)').consume()
        def acquire(tx):
            core=tx.run("MATCH (s:Snapshot {id:$core,status:'published',source_sha256:$hash}) RETURN s.id",core=m['core_release_id'],hash=m['source_sha256']).single()
            if not core: raise ValueError('Matching published core required')
            s=tx.run("MERGE (s:Snapshot {id:$id}) ON CREATE SET s.status='building',s.scope='entity-resolution',s.core_release_id=$core SET s._mutex=true RETURN properties(s) AS item",id=m['release_id'],core=m['core_release_id']).single()['item']
            if s.get('writer_token'):raise ValueError('Identity has an active/interrupted writer; inspect before recovery')
            tx.run('MATCH (s:Snapshot {id:$id}) REMOVE s._mutex',id=m['release_id']).consume()
            if s['status']!='published':tx.run('MATCH (s:Snapshot {id:$id}) SET s.writer_token=$token',id=m['release_id'],token=token).consume()
            return s['status']=='published'
        published=h.execute_write(acquire)
        if not published:
            for kind,info in m['files'].items():
                label='Alias' if kind=='aliases' else 'Identifier'
                def write(tx,batch):
                    count=0
                    for etype in ('Herb','Compound','Target'):
                        group=[r for r in batch if r['entity_type']==etype]
                        if group:
                            count+=tx.run(f'''UNWIND $rows AS row MATCH (e:{etype} {{release_id:$core,id:row.entity_id}})
                                MERGE (n:{label} {{release_id:$release,id:row.id}}) SET n+=row
                                MERGE (n)-[:RESOLVES_TO]->(e) RETURN count(n) AS count''',rows=group,core=m['core_release_id'],release=m['release_id']).single()['count']
                    if count!=len(batch): raise ValueError('Unresolved identity endpoints')
                batch=[]
                for line in (bundle/info['name']).open(encoding='utf-8'):
                    batch.append(json.loads(line))
                    if len(batch)==1000: h.execute_write(write,batch);batch=[]
                if batch: h.execute_write(write,batch)
                logger.info("import_completed", extra={"fields": {"kind": kind}})
        @unit_of_work(timeout=180)
        def finish(tx):
            report={}
            for kind,info in m['files'].items():
                label='Alias' if kind=='aliases' else 'Identifier'; n=fp=0
                for record in tx.run(f'MATCH (n:{label} {{release_id:$id}}) RETURN properties(n) AS item',id=m['release_id']):
                    row=dict(record['item']);row.pop('release_id');n+=1;fp=add_record_hash(fp,row)
                bad=tx.run(f'''MATCH (n:{label} {{release_id:$id}}) OPTIONAL MATCH (n)-[:RESOLVES_TO]->(e)
                    WITH n,collect(e) AS es WHERE size(es)<>1 OR es[0].id<>n.entity_id OR es[0].release_id<>$core
                    RETURN count(n) AS count''',id=m['release_id'],core=m['core_release_id']).single()['count']
                report[kind]=dict(count=n,invalid_links=bad,passed=n==info['count'] and f'{fp:064x}'==info['record_hash_sum'] and bad==0)
            if not all(r['passed'] for r in report.values()): raise ValueError('Identity audit failed')
            tx.run("MATCH (s:Snapshot {id:$id}) SET s.status='published',s.counts_json=$counts REMOVE s.writer_token",id=m['release_id'],counts=json.dumps({k:v['count'] for k,v in report.items()})).consume()
            tx.run('MERGE (s:IdentityState {id:$core}) SET s.release_id=$id',core=m['core_release_id'],id=m['release_id']).consume()
            return dict(release_id=m['release_id'],core_release_id=m['core_release_id'],datasets=report,passed=True,already_imported=published)
        return h.execute_write(finish)
