"""Graph acceptance tests: live DB tests use only isolated synthetic release namespaces."""
import json,os
import pytest
from app import graph,entity_resolution,service,agent,tools
from app.read_context import InvalidContext


def test_normalization_preserves_original_in_export(tmp_path):
    from scripts.synthetic_demo import generate
    versions=generate(tmp_path/'fixture')
    rows=[json.loads(line) for line in (tmp_path/'fixture/v1/identity/aliases.jsonl').read_text(encoding='utf-8').splitlines()]
    assert entity_resolution.normalize('  ＡLPHA  Beta ')=='alpha beta'
    assert any(r['raw']=='同名药' and r['entity_id']=='H0000001' for r in rows)
    assert any(r['raw']=='同名药' and r['entity_id']=='H0000002' for r in rows)
    assert versions[0]!=versions[1]


def test_default_does_not_fall_back_to_sqlite(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    monkeypatch.delenv('ETHNOMED_BACKEND',raising=False);monkeypatch.delenv('NEO4J_PASSWORD',raising=False)
    with TestClient(app, client=("127.0.0.1", 50000)) as c:
        assert c.get('/api/health').status_code==200
        assert c.get('/api/ready').status_code==503
        assert c.get('/api/stats').status_code==503
        assert c.post('/api/ask',json={'question':'黄芩有哪些成分？'}).status_code==503
        assert c.get('/api/graph/herbs/H0000001/compounds?after=C0000001').status_code==422


def test_invalid_reference_is_rejected_before_query(monkeypatch):
    monkeypatch.setenv('ETHNOMED_BACKEND','neo4j')
    assert service.get_evidence('g:not-a-json-pointer') is None
    assert service.get_evidence(service.pointer('q',{'name':'DELETE','arguments':{},'context':{}})) is None
    assert service.get_evidence(service.pointer('q',{'name':'paths','arguments':{'herb_id':'H0000001','limit':999},'context':{}})) is None


def test_readiness_requires_actual_expected_indexes():
    indexes=[{'name':name,'state':'ONLINE'} for name in graph.REQUIRED_INDEXES]
    assert graph.index_readiness(indexes)==(True,[])
    missing=indexes[:-1]
    assert not graph.index_readiness(missing)[0]
    indexes[0]['state']='POPULATING'
    assert not graph.index_readiness(indexes)[0]


@pytest.mark.skipif(os.getenv('ETHNOMED_GRAPH_TESTS')!='1',reason='Explicit local Neo4j required')
def test_live_graph_resolution_context_switch_citations_and_failure(tmp_path,monkeypatch):
    from scripts.synthetic_demo import generate,install
    from app.publication import switch
    from app.graph_import import import_bundle,audit
    from app.graph_bundle import load_manifest
    from fastapi.testclient import TestClient
    from app.main import app
    root=tmp_path/'synthetic';versions=generate(root);install(root)
    try:before=graph.status()['read_context']
    except graph.GraphUnavailable:before=versions[0]
    monkeypatch.setenv('ETHNOMED_BACKEND','neo4j');monkeypatch.setenv('ETHNOMED_RUNTIME',str(tmp_path/'runs'))
    try:
        switch(versions[0],reason='test synthetic v1')
        assert entity_resolution.search('同名药')['resolution']=='ambiguous'
        assert entity_resolution.search('Synthetic alpha')['resolution']=='unique_exact'
        assert entity_resolution.search('TEST_A:source_comp_id:X1')['items'][0]['item']['id']=='C0000001'
        assert entity_resolution.search('TEST_B:source_comp_id:X1')['items'][0]['item']['id']=='C0000002'
        assert entity_resolution.search('X1', entity_type='Compound')['resolution'] == 'no_match'
        symbol = entity_resolution.search('  Ｓynthetic ', entity_type='Target', context=versions[0])
        assert symbol['resolution'] == 'unique_exact' and symbol['read_context'] == versions[0]
        assert symbol['items'][0]['item']['id'] == 'T0000001'
        assert symbol['items'][0]['reasons'] == ['TEST:gene_symbol']
        assert entity_resolution.search('SYNTHETIC', entity_type='Compound')['resolution'] == 'no_match'
        assert entity_resolution.search("x' MATCH (n) DETACH DELETE n")['resolution']=='no_match'
        assert agent.ask('同名药有哪些成分？')['status']=='needs_clarification'
        called=False;original=tools.execute
        def switching(name,args):
            nonlocal called
            result=original(name,args)
            if not called:
                called=True;switch(versions[1],reason='switch during pinned workflow')
            return result
        monkeypatch.setattr(tools,'execute',switching)
        answer=agent.ask('合成甲药和合成乙药有哪些共同成分？')
        assert '1 个共同成分' in answer['answer'] and answer['read_context']==versions[0]
        assert agent.load_run(answer['run_id'])==answer
        for citation in answer['citations']:assert service.get_evidence(citation['id'])['text']==citation['text']
        assert graph.read('compare',first_id='H0000001',second_id='H0000002')['total']==2
        with service.request_scope(versions[0]):
            assert graph.read('compare',first_id='H0000001',second_id='H0000002',context=service.context())['total']==1
        with pytest.raises(InvalidContext):graph.read('compounds',herb_id='H0000001',context={'core_release_id':'unpublished'})
        with pytest.raises(InvalidContext):graph.read('compounds',herb_id='H0000001',context={**versions[0],'evidence_release_id':versions[1]['evidence_release_id']})
        with TestClient(app, client=("127.0.0.1", 50000)) as c:
            first=c.get('/api/graph/herbs/H0000001/compounds',params={**versions[0],'limit':1}).json()
            second=c.get('/api/graph/herbs/H0000001/compounds',params={**first['read_context'],'limit':1,'after':first['next_cursor']}).json()
            assert first['items'][0]['item']['id']!=second['items'][0]['item']['id'] and not second['truncated']
            assert c.get('/api/graph/targets/T0000001/herbs',params=versions[0]).json()['total']==2
            sub=c.get('/api/graph/herbs/H0000001/subgraph',params={**versions[0],'node_limit':3,'edge_limit':2}).json()
            assert len(sub['nodes'])<=3 and len(sub['edges'])<=2
            assert c.get('/api/graph/herbs/H9999999/subgraph',params=versions[0]).json()['nodes']==[]
        from app.profile_bundle import install as install_profile
        assert install_profile(root/'v1/profiles')['already_imported']
        profile_v1=json.loads((root/'v1/profiles/manifest.json').read_text())['release_id']
        profile_v2=json.loads((root/'v2/profiles/manifest.json').read_text())['release_id']
        with TestClient(app, client=("127.0.0.1", 50000)) as c:
            detail=c.get('/api/entities/herb/H0000001',params=versions[0])
            assert detail.status_code==200
            item=detail.json()
            assert item['item']['name']=='合成甲药' and item['counts']['compounds']==2
            assert item['profile']['release_id']==profile_v1 and item['read_context']==versions[0]
            assert any(a['value']=='甲药别名' for a in item['aliases']['items'])
            assert c.get('/api/entities/herb/H0000001',params={**versions[0],'profile_release_id':profile_v2}).status_code==409
            assert c.get('/api/entities/herb/H0000001',params={**versions[0],'profile_release_id':'missing'}).status_code==409
            assert c.get('/api/entities/herb/H9999999',params=versions[0]).status_code==404
            compound=c.get('/api/compounds/C0000001',params=versions[0]).json()
            assert compound['counts']=={'herbs':2,'associations':1,'targets':1}
            assert compound['identifiers']['total']>0
            targets=c.get('/api/graph/compounds/C0000001/targets',params=versions[0]).json()
            assert targets['items'][0]['item']['id']=='T0000001'
            assert targets['items'][0]['association']['activity_relation']=='<'
            assert c.get('/api/entities/target/T0000001',params=versions[0]).json()['counts']['compounds']==1
        # Failed staged release cannot change published pointers.
        staging=root/'v1/core';m=load_manifest(staging);bad=dict(m);bad['files']=json.loads(json.dumps(m['files']));bad['files']['herbs']['count']+=1
        (staging/'manifest.json').write_text(json.dumps(bad))
        active=graph.status()['read_context']
        with pytest.raises(ValueError,match='audit failed'):import_bundle(staging,publish=True)
        assert graph.status()['read_context']==active
        (staging/'manifest.json').write_text(json.dumps(m))
        assert import_bundle(staging,publish=True,activate=False)['already_imported']
    finally:
        switch(before,reason='restore pre-test compatible research tuple')
