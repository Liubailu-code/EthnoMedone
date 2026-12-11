"""Offline structured-field extension; immutable core properties remain untouched."""
import json,uuid
from pathlib import Path
from neo4j import unit_of_work
from app import graph
from app.graph_bundle import DEFAULT_SOURCE,source_connection,file_hash,canonical,add_record_hash
from app.evidence_bundle import Writer

HERB_FIELDS = ('herb_id','herb_key','latin_name','latin_name_binomial','cn_name','pinyin',
    'ethnic_names_native','ethnic_names_cn','ethnic_names_pinyin','latin_synonyms_raw','family','family_cn',
    'species_cn','aliases_cn','ethnic_group','ethnic_group_en','source_books','drug_category','use_part',
    'habitat','cultivation','harvesting','processing','morphology','physicochemical','theoretical_class',
    'nature','flavor','characteristics','standard_inclusion','conservation_status','resource_sustainability')
COMPOUND_FIELDS = ('compound_id','compound_key','preferred_name','evidence_level','inchikey','smiles',
    'canonical_smiles','molecular_formula','molecular_weight','pubchem_cid','cas_no','chembl_id','drugbank_id',
    'source_dbs','source_comp_ids','n_sources')


def build(source, output, *, synthetic=False):
    source=Path(source).resolve(strict=True);output=Path(output).resolve()
    if (not synthetic and source!=DEFAULT_SOURCE.resolve()) or (synthetic and source==DEFAULT_SOURCE.resolve()):
        raise ValueError('Only the configured source or an explicit synthetic source is allowed')
    if source.is_relative_to(output) or (not synthetic and output.is_relative_to(source.parent)):
        raise ValueError('Output must be separate from the read-only originals')
    digest=file_hash(source);output.mkdir(parents=True,exist_ok=False);writer=Writer(output,'profiles')
    counts={}
    try:
        with source_connection(source) as db:
            for table, fields, key in [('herbs',HERB_FIELDS,'herb_id'),('compounds',COMPOUND_FIELDS,'compound_id')]:
                available={r[1] for r in db.execute('PRAGMA table_info('+table+')')}
                columns=[f for f in fields if f in available];count=0
                for raw in db.execute('SELECT '+','.join(columns)+' FROM '+table+' ORDER BY '+key):
                    row={k:v for k,v in dict(raw).items() if v is not None and v!=''}
                    writer.write(dict(id=row[key],entity_type='Herb' if table=='herbs' else 'Compound',
                        fields_json=json.dumps(row,ensure_ascii=False,sort_keys=True,separators=(',',':')),
                        source_table=table,source_sha256=digest))
                    count+=1
                counts[table]=count
        info=writer.finish()
    finally:
        writer.stream.close()
    if file_hash(source)!=digest:raise ValueError('Source changed during export')
    manifest=dict(format='entity-profile-v1',release_id='profile-'+info['sha256'][:32],core_release_id='core-'+digest[:24],
        source_sha256=digest,file=info,counts=counts,data_kind='synthetic' if synthetic else 'private-research-core')
    (output/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
    return manifest


def install(bundle):
    bundle=Path(bundle);m=json.loads((bundle/'manifest.json').read_text(encoding='utf-8'))
    if m['format']!='entity-profile-v1' or m['file']['name']!='profiles.jsonl' or file_hash(bundle/'profiles.jsonl')!=m['file']['sha256']:
        raise ValueError('Invalid profile bundle')
    token=uuid.uuid4().hex;params=dict(release=m['release_id'],core=m['core_release_id'],hash=m['source_sha256'])
    with graph.session() as h:
        for ddl in [
            'CREATE CONSTRAINT profile_key IF NOT EXISTS FOR (n:EntityProfile) REQUIRE (n.release_id,n.id) IS UNIQUE',
            'CREATE CONSTRAINT profile_state_key IF NOT EXISTS FOR (n:ProfileState) REQUIRE n.id IS UNIQUE',
            'CREATE INDEX alias_entity IF NOT EXISTS FOR (n:Alias) ON (n.release_id,n.entity_type,n.entity_id)',
            'CREATE INDEX identifier_entity IF NOT EXISTS FOR (n:Identifier) ON (n.release_id,n.entity_type,n.entity_id)']:
            h.execute_write(lambda tx,q:tx.run(q).consume(),ddl)
        h.run('CALL db.awaitIndexes(120)').consume()
        def acquire(tx):
            if not tx.run("MATCH (s:Snapshot {id:$core,status:'published',source_sha256:$hash}) RETURN s.id",params).single():
                raise ValueError('Matching published core required')
            state=tx.run("MERGE (s:Snapshot {id:$release}) ON CREATE SET s.status='building',s.scope='entity-profile',s.core_release_id=$core SET s._mutex=true RETURN properties(s) AS item",params).single()['item']
            if state.get('writer_token'):raise ValueError('An active/interrupted profile writer must be inspected')
            tx.run('MATCH (s:Snapshot {id:$release}) REMOVE s._mutex',params).consume()
            if state['status']=='published':return False
            tx.run('MATCH (s:Snapshot {id:$release}) SET s.writer_token=$token',{**params,'token':token}).consume();return True
        acquired=h.execute_write(acquire)
        try:
            if acquired:
                def write(tx, batch):
                    for label in ('Herb','Compound'):
                        group=[r for r in batch if r['entity_type']==label]
                        if not group:continue
                        count=tx.run(f'''UNWIND $rows AS row MATCH (e:{label} {{release_id:$core,id:row.id}})
                            MERGE (n:EntityProfile {{release_id:$release,id:row.id}}) SET n+=row
                            MERGE (n)-[:PROFILE_OF]->(e) RETURN count(n) AS total''',{**params,'rows':group}).single()['total']
                        if count!=len(group):raise ValueError('Unknown profile endpoint')
                batch=[]
                for line in (bundle/'profiles.jsonl').open(encoding='utf-8'):
                    batch.append(json.loads(line))
                    if len(batch)==1000:h.execute_write(write,batch);batch=[]
                if batch:h.execute_write(write,batch)
            @unit_of_work(timeout=180)
            def finish(tx):
                count=fp=0
                for record in tx.run('MATCH (n:EntityProfile {release_id:$release}) RETURN properties(n) AS item',params):
                    row=dict(record['item']);row.pop('release_id');fp=add_record_hash(fp,row);count+=1
                bad=tx.run('''MATCH (n:EntityProfile {release_id:$release}) OPTIONAL MATCH (n)-[:PROFILE_OF]->(e)
                    WITH n,collect(e) AS es WHERE size(es)<>1 OR es[0].id<>n.id OR es[0].release_id<>$core OR NOT n.entity_type IN labels(es[0])
                    RETURN count(n) AS total''',params).single()['total']
                if count!=m['file']['count'] or f'{fp:064x}'!=m['file']['record_hash_sum'] or bad:
                    raise ValueError('Profile count, fingerprint or endpoint audit failed')
                tx.run("MATCH (s:Snapshot {id:$release}) SET s.status='published',s.counts_json=$counts REMOVE s.writer_token",{**params,'counts':json.dumps(m['counts'])}).consume()
                tx.run('MERGE (s:ProfileState {id:$core}) SET s.release_id=$release',params).consume()
                return dict(passed=True,count=count,invalid_endpoints=bad,release_id=m['release_id'],core_release_id=m['core_release_id'],already_imported=not acquired)
            return h.execute_write(finish)
        finally:
            if acquired:h.execute_write(lambda tx:tx.run('MATCH (s:Snapshot {id:$release,writer_token:$token}) REMOVE s.writer_token',{**params,'token':token}).consume())
