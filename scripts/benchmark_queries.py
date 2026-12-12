"""Warm graph/HTTP benchmarks and matched read-only SQL comparisons. No invented scores."""
import argparse,csv,json,os,platform,statistics,sys,time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import httpx
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app import graph,entity_resolution
from app.graph_bundle import DEFAULT_SOURCE,source_connection


def percentile(values,p):
    values=sorted(values);i=(len(values)-1)*p;a=int(i);return values[a]+(values[min(a+1,len(values)-1)]-values[a])*(i-a)


def benchmark(base_url,report_dir=Path('reports'),repeats=20):
    report_dir=Path(report_dir);report_dir.mkdir(exist_ok=True);plans=report_dir/'query-plans';plans.mkdir(exist_ok=True)
    state=graph.status();ctx=state['read_context'];release=ctx['core_release_id'];samples=[]
    with source_connection(DEFAULT_SOURCE) as db:
        ids={name:db.execute('SELECT herb_id FROM herbs WHERE cn_name=?',(name,)).fetchone()[0] for name in ['黄芩','黄连','甘草','苦参','金银花','连翘']}
        high=db.execute('SELECT herb_id,count(*) AS n FROM herb_compound GROUP BY herb_id ORDER BY n DESC LIMIT 1').fetchone()[0]
        low=db.execute('SELECT herb_id,count(*) AS n FROM herb_compound GROUP BY herb_id ORDER BY n LIMIT 1').fetchone()[0]
        cid=db.execute('SELECT compound_id FROM herb_compound WHERE herb_id=? ORDER BY compound_id LIMIT 1',(ids['黄芩'],)).fetchone()[0]
        tid=db.execute('SELECT target_id FROM compound_target ORDER BY target_id LIMIT 1').fetchone()[0]
    workloads=[]
    def add(key,name,params,path,http_params=None):workloads.append(dict(key=key,name=name,params={'release_id':release,'after':'','source':'','limit':20,**params},path=path,http_params=http_params or {}))
    for key,h in [('normal',ids['黄芩']),('high',high),('low',low),('empty','H9999999')]:add('compounds-'+key,'compounds',{'herb_id':h},f'/api/graph/herbs/{h}/compounds')
    for a,b in [('黄芩','黄连'),('甘草','苦参'),('金银花','连翘')]:add('compare-'+a+b,'compare_page',dict(first_id=ids[a],second_id=ids[b]),'/api/graph/compare',dict(first_id=ids[a],second_id=ids[b]))
    add('reverse-compound','reverse_compound',{'compound_id':cid},f'/api/graph/compounds/{cid}/herbs')
    add('reverse-target','reverse_target',{'target_id':tid},f'/api/graph/targets/{tid}/herbs')
    add('paths-high','paths',{'herb_id':high},f'/api/graph/herbs/{high}/paths')
    add('exact-id','herb',{'herb_id':ids['黄芩']},'/api/graph/resolve',dict(q=ids['黄芩']))
    add('fuzzy','search',{'query':'黄'},'/api/graph/herbs',dict(q='黄'))
    # Additional provenance workloads use the same exact published evidence context.
    from app.evidence import RELATION_QUERY,RECORD_QUERY
    path=graph.read('compounds',context=ctx,herb_id=ids['黄芩'],limit=1)['items'][0]['relation_id']
    params=dict(release_id=ctx['evidence_release_id'],core_release_id=release,relation_id=path,after='',limit=20)
    with graph.session() as h:
        rows=h.execute_read(lambda tx:[r.data() for r in tx.run(RELATION_QUERY,params)])
    workloads.append(dict(key='source-page',query=RELATION_QUERY,params=params,path=f'/api/graph/relations/{path}/evidence',http_params={}))
    record=rows[0]['record']['id']
    workloads.append(dict(key='source-reread',query=RECORD_QUERY,params={**params,'record_id':record},path=f'/api/graph/evidence/{record}',http_params={'release_id':ctx['evidence_release_id']}))
    def measure(w,kind,client=None,concurrency=1,phase='warm'):
        started=time.perf_counter();error=None;size=0;db_ms=None
        try:
            if kind=='driver_read':
                with graph.session() as h:
                    from neo4j import unit_of_work
                    def run(tx):
                        result=tx.run(w.get('query') or graph.QUERIES[w['name']],w['params']);data=list(result);summary=result.consume()
                        return len(data),(summary.result_available_after or 0)+(summary.result_consumed_after or 0)
                    size,db_ms=h.execute_read(unit_of_work(timeout=10)(run))
            else:
                response=client.get(w['path'],params={**ctx,**w['http_params']});response.raise_for_status();data=response.json();size=len(data.get('items',[])) if isinstance(data,dict) else 0
        except Exception as exc:error=type(exc).__name__
        return dict(workload=w['key'],kind=kind,concurrency=concurrency,phase=phase,elapsed_ms=(time.perf_counter()-started)*1000,server_reported_ms=db_ms,rows=size,error=error)
    with httpx.Client(base_url=base_url,timeout=20) as client:
        for w in workloads:
            for kind in ['driver_read','http']:
                samples.append(measure(w,kind,client,phase='first_observed'))
                for _ in range(5):measure(w,kind,client,phase='warmup')
                for _ in range(repeats):samples.append(measure(w,kind,client))
            print('Benchmarked '+w['key'],flush=True)
            query=w.get('query') or graph.QUERIES[w['name']]
            with graph.session() as h:
                def profile(tx):
                    r=tx.run('PROFILE '+query,w['params']);list(r);s=r.consume()
                    return dict(plan=s.profile,available_ms=s.result_available_after,consumed_ms=s.result_consumed_after)
                plan=h.execute_read(profile)
            (plans/(w['key']+'.json')).write_text(json.dumps(plan,ensure_ascii=False,indent=2,default=str),encoding='utf-8')
        for n in [1,4,8]:
            begun=time.perf_counter()
            with ThreadPoolExecutor(max_workers=n) as pool:
                mixed=list(pool.map(lambda i:measure(workloads[i%len(workloads)],'http',client,n,'concurrent'),range(56)))
            elapsed=time.perf_counter()-begun;samples.extend(mixed)
            for row in mixed:row['batch_seconds']=elapsed
    raw=report_dir/'query-benchmark-samples.csv'
    keys=['workload','kind','concurrency','phase','elapsed_ms','server_reported_ms','rows','error','batch_seconds']
    with raw.open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,keys);writer.writeheader();writer.writerows(samples)
    groups=[]
    for kind in ['driver_read','http']:
        for w in workloads:
            rows=[r for r in samples if r['kind']==kind and r['workload']==w['key'] and r['phase']=='warm'];times=[r['elapsed_ms'] for r in rows]
            groups.append(dict(workload=w['key'],kind=kind,p50_ms=statistics.median(times),p95_ms=percentile(times,.95),maximum_ms=max(times),errors=sum(bool(r['error']) for r in rows),samples=len(rows)))
    concurrent=[]
    for n in [1,4,8]:
        rows=[r for r in samples if r['phase']=='concurrent' and r['concurrency']==n];times=[r['elapsed_ms'] for r in rows]
        concurrent.append(dict(concurrency=n,p95_ms=percentile(times,.95),throughput_per_second=len(rows)/rows[0]['batch_seconds'],errors=sum(bool(r['error']) for r in rows)))
    sql=[]
    # Identical ordered ID outputs, LIMIT and existing source indexes; plans are preserved.
    for a,b in [('黄芩','黄连'),('甘草','苦参'),('金银花','连翘')]:
        query='SELECT a.compound_id AS id FROM herb_compound a JOIN herb_compound b ON a.compound_id=b.compound_id WHERE a.herb_id=? AND b.herb_id=? ORDER BY a.compound_id LIMIT 20'
        values=(ids[a],ids[b]);times=[]
        with source_connection(DEFAULT_SOURCE) as db:
            plan=[list(r) for r in db.execute('EXPLAIN QUERY PLAN '+query,values)]
            for i in range(5+repeats):
                begun=time.perf_counter();expected=[r[0] for r in db.execute(query,values)];duration=(time.perf_counter()-begun)*1000
                if i>=5:times.append(duration)
        actual=[r['id'] for r in graph.read('compare',context=ctx,first_id=values[0],second_id=values[1],limit=20)['items']]
        sql.append(dict(names=[a,b],same_output=expected==actual,p50_ms=statistics.median(times),p95_ms=percentile(times,.95),raw_ms=times,explain=plan))
    report=dict(scope='local warm development benchmark; first_observed is not OS/database cold cache',read_context=ctx,
        environment=dict(platform=platform.platform(),python=platform.python_version(),cpu_count=os.cpu_count(),driver_pool=8,transaction_timeout_seconds=10),
        protocol=dict(workloads=len(workloads),warmup=5,repeats=repeats,notes=['driver_read includes driver/transaction overhead','server_reported_ms is Neo4j summary timing, not pure disk I/O','HTTP includes count/context/serialization','fuzzy driver search and alias HTTP search have different semantics; do not compare them as identical queries','SQL comparisons cover only matched comparison ID outputs','unreported memory/cache metrics: N/A']),
        indexes=state['indexes'],summary=groups,concurrency=concurrent,sql_comparison=sql,raw_csv=str(raw),all_requests_succeeded=not any(r['error'] for r in samples))
    (report_dir/'query-benchmark.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({'all_requests_succeeded':report['all_requests_succeeded'],'concurrency':concurrent},indent=2))
    return report


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--base-url',default='http://127.0.0.1:8001');p.add_argument('--local',action='store_true');a=p.parse_args()
    if a.local:
        from identities import local_environment
        local_environment()
    benchmark(a.base_url)
