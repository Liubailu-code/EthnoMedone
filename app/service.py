"""Single online read path. SQLite is available only as an explicit historical baseline."""
import base64
import json
from app.settings import Settings
from contextlib import contextmanager
from contextvars import ContextVar
from app import graph, evidence, entity_resolution, repository, retrieval
from app.read_context import resolve

MAX_CITATION_ID = 5000
_current=ContextVar('read_context',default=None)
_snapshot_kind=ContextVar('snapshot_kind',default=None)


def backend():
    value=Settings.from_env().backend
    if value not in ('neo4j','sqlite-baseline'):raise ValueError('Unknown ETHNOMED_BACKEND')
    return value


@contextmanager
def request_scope(context=None):
    if backend() == 'sqlite-baseline':
        pinned, kind = None, repository.snapshot_kind()
    else:
        with graph.session() as h:
            pinned, snapshot = h.execute_read(lambda tx: resolve(tx, context, require_evidence=True))
        if not pinned.identity_release_id:
            raise graph.GraphUnavailable('别名与标识解析尚未发布。')
        kind = snapshot.get('data_kind')
    token=_current.set(pinned)
    kind_token=_snapshot_kind.set(kind)
    try:yield pinned
    finally:
        _snapshot_kind.reset(kind_token)
        _current.reset(token)


def context():return _current.get()


def snapshot_kind():
    kind = _snapshot_kind.get()
    # A deterministic report can be created before entering its read scope.
    if kind is None and backend() == 'sqlite-baseline':
        return repository.snapshot_kind()
    return kind


def data_mode(kind=None):
    if kind is None:
        kind = snapshot_kind()
    return 'historical-subset' if backend() == 'sqlite-baseline' and kind != 'synthetic' else kind


def stats(*, graph_status=None):
    if backend() == 'sqlite-baseline':
        data = repository.stats()
        mode = data_mode(data['snapshot'].get('data_kind'))
        return {**data, 'backend':'sqlite-baseline', 'data_mode':mode, 'capabilities':{'vector':False,'text':True}}
    result=graph_status if graph_status is not None else graph.status()
    return {**result,'counts':json.loads(result['snapshot']['counts_json']),'version':result['snapshot']['id']}


def search(query,limit=8):
    if backend()=='sqlite-baseline':return repository.search(query,limit)
    result=entity_resolution.search(query,limit,entity_type='Herb',context=context())
    return {**result,'items':[{**r['item'],'match_level':r['match_level'],'reasons':r.get('reasons',[r.get('reason')])} for r in result['items']]}


def herb(identifier,limit=20):
    if backend()=='sqlite-baseline':return repository.herb(identifier,limit)
    result=graph.read('herb',herb_id=identifier,context=context(),limit=1)
    if not result['items']:return None
    out=graph.read('compounds',herb_id=identifier,context=result['read_context'],limit=limit)

    return herb_detail(result['items'][0]['item'], out)


def herb_detail(item, out):
    return {**item,'compound_count':out['total'],'compounds':[r['item'] for r in out['items']],
        'read_context':out['read_context'],'truncated':out['truncated'],'next_cursor':out['next_cursor']}


def pointer(prefix,payload):
    return prefix+':'+base64.urlsafe_b64encode(json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode()).decode().rstrip('=')


def source_document(row, release):
    record = row["record"]
    assertion = row["assertion"]
    kind = record.get("record_kind")
    subject = row.get("subject_name") or row["subject_id"]
    target = row.get("object_name") or row["object_id"]
    path = record.get("source_path") or ""
    locator = "unknown"
    detail = "记录类型待识别。"
    if kind == "query_csv":
        locator = record.get("csv_record") or "unknown"
        detail = f"数据库导入记录，CSV 行位 {locator}。"
    elif kind == "source_aggregate":
        locator = "aggregate"
        observation = row.get("observation") or {}
        activity = " ".join(str(observation[k]) for k in
                            ("activity_type", "activity_relation", "activity_value", "activity_unit")
                            if observation.get(k) not in (None, ""))
        detail = (f"活性 {activity}。" if activity else "") + "来源聚合记录不代表单次实验。"
    elif kind == "reviewed_pdf_candidate":
        locator = record.get("source_locator") or "unknown"
        detail = (f"PDF 关系候选，定位 {locator}；导入状态 {record.get('import_status') or 'unknown'}；"
                  f"科学审核状态 {assertion.get('scientific_review_status') or 'unknown'}。")
    return dict(id=pointer("g", {"release": release, "record": record["id"]}),
                title="关系来源 · " + str(record.get("source") or "未标注"),
                text=f"{subject} → {target}；来源 {record.get('source') or '未标注'}；定位 {path}；{detail}导入状态不等于科学审核。",
                source=record.get("source"), source_locator=f"{path} #{locator}",
                entity_id=row["subject_id"], object_id=row["object_id"], predicate=assertion.get("predicate"),
                source_version=release, identity_level="not_applicable", core_release_id=assertion.get("core_release_id"),
                record=record, observation=row.get("observation"))


RECEIPT_ARGS={'compounds':{'herb_id'},'compare':{'first_id','second_id'},'paths':{'herb_id'},'reverse_target':{'target_id'},'reverse_compound':{'compound_id'}}


def receipt(name,args,result):
    label={'compounds':'药材—成分关系','compare':'共同成分','paths':'靶点关联路径','reverse_target':'反向关联路径','reverse_compound':'关联药材'}[name]
    entity_ids = [args[key] for key in sorted(RECEIPT_ARGS[name])]
    return dict(id=pointer('q',{'name':name,'arguments':args,'context':result['read_context']}),title='固定图查询结果凭据',
        text=f"固定已发布核心版本 {result['release_id']}；范围 {', '.join(entity_ids)}；{label}总数 {result['total']}；本页 {len(result['items'])} 条。计数来自固定 Cypher；数据库关联不代表临床疗效。",
        source='project-query-receipt',entity_id=entity_ids[0],source_version=result['release_id'],identity_level='not_applicable')


def graph_tool(name,args,limit,*,read_context=None):
    result=graph.read(name,context=read_context if read_context is not None else context(),**args,limit=limit)
    citations=[receipt(name,{**args,'limit':limit},result)]
    relations=[]
    if name in ('compounds','reverse_compound'):relations=[r['relation_id'] for r in result['items']]
    elif name in ('paths','reverse_target'):relations=[key for r in result['items'] for key in (r['hc_relation_id'],r['association']['id'])]
    elif name=='compare':
        from app.graph_bundle import relation_id
        relations=[relation_id('herb_compound',{'herb_id':hid,'compound_id':r['id']}) for r in result['items'] for hid in (args['first_id'],args['second_id'])]
    # At most 20 tool rows and two relations per row; one representative per relation.
    if relations:
        with graph.session() as handle:
            from neo4j import unit_of_work
            rows=handle.execute_read(unit_of_work(timeout=10)(evidence.representative_records), relations,
                core_release_id=result['release_id'], evidence_release_id=result['read_context']['evidence_release_id'])
        citations.extend(source_document(r,result['read_context']['evidence_release_id']) for r in rows)
    return {**result,'citations':citations}


METHOD=dict(id='method:identity',title='项目方法说明',text='A/B/C 是实体匹配信息，不是药效或临床证据等级。accepted 为导入状态；结构化图关系查询不是文本混合 RAG。',source='project-method',entity_id='',source_version='2026-11-29',identity_level='not_applicable')


def get_evidence(identifier):
    if backend()=='sqlite-baseline':return repository.evidence(identifier)
    if identifier==METHOD['id']:return METHOD
    if len(identifier)>MAX_CITATION_ID:return None
    try:
        prefix,encoded=identifier.split(':',1)
        payload=json.loads(base64.urlsafe_b64decode(encoded+'='*(-len(encoded)%4)))
        if prefix=='x':
            from app import hybrid_retrieval
            return (hybrid_retrieval.lookup(hybrid_retrieval.TextPointer.model_validate(payload))
                    if hybrid_retrieval.enabled() else None)
        if prefix=='g':
            if set(payload)!={'record','release'}:return None
            row=evidence.record(payload['record'],payload['release'])
            return source_document(row,payload['release']) if row else None
        if prefix=='a':
            from app.tools import read_analysis_receipt
            return read_analysis_receipt(payload)
        if prefix=='q':
            if set(payload)!={'name','arguments','context'}:return None
            name=payload['name'];args=payload['arguments'];ctx=payload['context']
            if name not in RECEIPT_ARGS or not (RECEIPT_ARGS[name]|{'limit'})<=set(args) or set(args)-(RECEIPT_ARGS[name]|{'limit','source'}) or not isinstance(args['limit'],int) or not 1<=args['limit']<=20:return None
            if any(not isinstance(v,str) or len(v)>300 for k,v in args.items() if k!='limit'):return None
            if not isinstance(ctx,dict) or set(ctx)!={'core_release_id','evidence_release_id','identity_release_id'} or not all(isinstance(v,str) and len(v)<=120 for v in ctx.values()):return None
            result=graph.read(name,context=ctx,**args)
            return receipt(name,args,result)
    except (ValueError,TypeError,KeyError):return None
    return None
