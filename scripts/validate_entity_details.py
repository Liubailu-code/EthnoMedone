"""Local detail acceptance against the configured source, without exporting raw fields."""
import argparse,json,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
from app.main import app
from app import graph
from app.graph_bundle import DEFAULT_SOURCE,source_connection,file_hash
from app.profile_bundle import HERB_FIELDS,COMPOUND_FIELDS


def validate():
    digest=file_hash(DEFAULT_SOURCE)
    ctx=graph.status()['read_context']
    assert ctx['core_release_id']=='core-'+digest[:24], 'Current release must match audited source'
    samples=[]
    with source_connection(DEFAULT_SOURCE) as db,TestClient(app) as c:
        for kind,key,table,identifier,fields in [
                ('herb','herb_id','herbs','H0003668',HERB_FIELDS),
                ('compound','compound_id','compounds','C0002526',COMPOUND_FIELDS),
                ('compound','compound_id','compounds','C0003968',COMPOUND_FIELDS)]:
            response=c.get('/api/entities/'+kind+'/'+identifier,params=ctx)
            assert response.status_code==200
            data=response.json()
            raw=dict(db.execute('SELECT * FROM '+table+' WHERE '+key+'=?',(identifier,)).fetchone())
            expected={k:raw[k] for k in fields if k in raw and raw[k] is not None and raw[k]!=''}
            assert all(data['item'].get(k)==v for k,v in expected.items())
            assert data['profile']['source_sha256']==digest and data['profile']['available']
            assert data['read_context']==ctx
            assert c.get('/api/entities/'+kind+'/'+identifier,params={**ctx,'profile_release_id':data['profile']['release_id']}).json()['item']==data['item']
            samples.append(dict(entity_type=kind,id=identifier,matched_structured_fields=len(expected),counts=data['counts'],profile_release_id=data['profile']['release_id']))
        rows=[];cursor=''
        while True:
            out=c.get('/api/graph/compounds/C0003968/targets',params={**ctx,'limit':20,'after':cursor}).json()
            rows.extend(out['items'])
            if not out['truncated']:break
            assert out['next_cursor']!=cursor;cursor=out['next_cursor']
        assert len(rows)==len({r['association']['id'] for r in rows})==out['total']==59
        assert len({r['item']['id'] for r in rows})==39
        assert c.get('/api/entities/herb/H9999999',params=ctx).status_code==404
        assert c.get('/api/entities/herb/H0003668',params={**ctx,'profile_release_id':'unpublished'}).status_code==409
        assert c.get('/api/entities/unsafe/H0003668',params=ctx).status_code==422
    assert file_hash(DEFAULT_SOURCE)==digest
    return dict(passed=True,date='2026-11-29',read_context=ctx,source_sha256=digest,source_unchanged=True,
        samples=samples,target_pagination=dict(records=len(rows),distinct_targets=39,duplicates=0),
        validation_scope='live API, source-field equality and pagination; not independent QA accuracy')



if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--local',action='store_true');p.add_argument('--report',type=Path,default=Path('reports/entity-details-validation.json'));a=p.parse_args()
    if a.local:
        from identities import local_environment
        local_environment()
    result=validate();a.report.parent.mkdir(parents=True,exist_ok=True);a.report.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8');print(json.dumps(result,ensure_ascii=False,indent=2))
