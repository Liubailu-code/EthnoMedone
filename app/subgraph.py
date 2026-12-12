"""Budget-limited subgraphs; evidence nodes remain in the source sidebar."""
from app import graph

graph.QUERIES['subgraph_paths']=graph.QUERIES['paths']


def local(herb_id,*,context=None,node_limit=80,edge_limit=150,source=''):
    if not 3<=node_limit<=80 or not 2<=edge_limit<=150:raise ValueError('Invalid graph budget')
    out=graph.read('subgraph_paths',herb_id=herb_id,source=source,context=context,limit=100)
    seed=graph.read('herb',herb_id=herb_id,context=out['read_context'],limit=1)
    nodes={};edges={};omitted=out['truncated']
    if not seed['items']:return {**out,'nodes':[],'edges':[],'seed':herb_id,'truncated':False}
    h=seed['items'][0]['item'];nodes[h['id']]=dict(id=h['id'],name=h.get('name'),kind='Herb')
    candidates=[]
    for r in out['items']:
        c=dict(id=r['compound_id'],name=r.get('compound_name'),kind='Compound')
        t=dict(id=r['target_id'],name=r.get('gene_symbol') or r.get('target_name'),kind='Target')
        candidates.append(([c,t],[dict(id=r['hc_relation_id'],source=herb_id,target=c['id'],kind='CONTAINS'),dict(id=r['association']['id'],source=c['id'],target=t['id'],kind='HAS_TARGET_ASSOCIATION')]))
    # Also show HC-only neighborhoods (bounded in the database).
    if not candidates:
        hc=graph.read('compounds',herb_id=herb_id,context=out['read_context'],limit=min(node_limit-1,edge_limit))
        omitted|=hc['truncated']
        for r in hc['items']:
            if source and source not in (r.get('sources') or '').split('|'):continue
            candidates.append(([dict(id=r['item']['id'],name=r['item'].get('name'),kind='Compound')],[dict(id=r['relation_id'],source=herb_id,target=r['item']['id'],kind='CONTAINS')]))
    for ns,es in candidates:
        if len(nodes.keys()|{n['id'] for n in ns})>node_limit or len(edges.keys()|{e['id'] for e in es})>edge_limit:
            omitted=True;continue
        nodes.update({n['id']:n for n in ns});edges.update({e['id']:e for e in es})
    return dict(release_id=out['release_id'],read_context=out['read_context'],seed=herb_id,nodes=list(nodes.values()),edges=list(edges.values()),
        truncated=omitted,budget=dict(nodes=node_limit,edges=edge_limit,hops=2,candidate_paths=100),
        scope='仅显示受限局部路径；导出范围与当前画布一致。')
