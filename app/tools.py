"""One registry shared by the deterministic workflow and optional LLM."""
from pydantic import BaseModel, ConfigDict, Field
from app import repository, retrieval


class QueryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=300)
    limit: int = Field(default=6, ge=1, le=20)


class HerbArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    herb_id: str = Field(pattern=r"^H\d{7}$")
    limit: int = Field(default=6, ge=1, le=20)


class CompareArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    first_id: str = Field(pattern=r"^H\d{7}$")
    second_id: str = Field(pattern=r"^H\d{7}$")
    limit: int = Field(default=6, ge=1, le=20)


def run_compounds(args):
    item = repository.herb(args.herb_id, args.limit)
    if not item:
        return {"error": "unknown_herb", "citations": []}
    citations = repository.compound_evidence(args.herb_id, args.limit)
    overview = repository.evidence("herb:" + args.herb_id)
    return {"herb": item, "citations": ([overview] if overview else []) + citations}


def run_comparison(args):
    if args.first_id == args.second_id or not repository.herb(args.first_id, 1) or not repository.herb(args.second_id, 1):
        raise ValueError("比较需要两个不同且存在的药材ID")
    result = repository.compare(args.first_id, args.second_id, args.limit)
    ids = ["herb:" + args.first_id, "herb:" + args.second_id]
    for item in result["items"]:
        ids.extend([f"hc:{args.first_id}:{item['id']}", f"hc:{args.second_id}:{item['id']}"])
    result["citations"] = [doc for key in ids if (doc := repository.evidence(key))]
    return result


def run_targets(args):
    rows = repository.targets_for(args.herb_id, args.limit)
    citations = [repository.target_document(row) for row in rows]
    for compound_id in dict.fromkeys(row["compound_id"] for row in rows):
        hc = repository.evidence(f"hc:{args.herb_id}:{compound_id}")
        if hc:
            citations.append(hc)
    return {"items": rows, "citations": citations}


BASELINE_REGISTRY = {
    "search_herbs": (QueryArgs, "按名称或拉丁名查找当前快照的药材ID。", lambda a: {**repository.search(a.query, a.limit), "citations": []}),
    "get_compounds": (HerbArgs, "按药材ID查询成分、总数及来源证据。", run_compounds),
    "compare_herbs": (CompareArgs, "比较两味药材的共同成分，返回总数和双方证据。", run_comparison),
    "search_evidence": (QueryArgs, "检索当前范围内的证据片段与方法说明。", lambda a: {"citations": retrieval.search(a.query, a.limit)}),
    "get_targets": (HerbArgs, "查询药材经成分连接的靶点来源记录；不代表作用机制。", run_targets),
}


class PathArgs(HerbArgs):
    source: str = Field(default='',max_length=100)


class TargetArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target_id: str = Field(pattern=r'^T\d{7}$')
    source: str = Field(default='',max_length=100)
    limit: int = Field(default=6,ge=1,le=20)


class CompoundArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    compound_id: str = Field(pattern=r'^C\d{7}$')
    limit: int = Field(default=6,ge=1,le=20)


def graph_compounds(args):
    from app import service
    herb=service.herb(args.herb_id,args.limit)
    if not herb:return {'error':'unknown_herb','citations':[]}
    return {**service.graph_tool('compounds',{'herb_id':args.herb_id},args.limit),'herb':herb}


def graph_compare(args):
    from app import service
    if args.first_id==args.second_id or not service.herb(args.first_id,1) or not service.herb(args.second_id,1):
        raise ValueError('比较需要两个不同且存在的药材ID')
    return service.graph_tool('compare',{'first_id':args.first_id,'second_id':args.second_id},args.limit)


from app import service
REGISTRY = {
    'search_herbs':(QueryArgs,'按主名、别名或业务 ID 解析药材；歧义必须澄清。',lambda a:{**service.search(a.query,a.limit),'citations':[]}),
    'get_compounds':(HerbArgs,'固定版本查询药材成分与总数。',graph_compounds),
    'compare_herbs':(CompareArgs,'固定版本精确计算共同成分。',graph_compare),
    'get_targets':(PathArgs,'受限两跳靶点路径，保持来源聚合语义。',lambda a:service.graph_tool('paths',{'herb_id':a.herb_id,'source':a.source},a.limit)),
    'reverse_target':(TargetArgs,'靶点经成分反向关联药材。',lambda a:service.graph_tool('reverse_target',{'target_id':a.target_id,'source':a.source},a.limit)),
    'reverse_compound':(CompoundArgs,'成分反向关联药材。',lambda a:service.graph_tool('reverse_compound',{'compound_id':a.compound_id},a.limit)),
    'search_evidence':(QueryArgs,'仅返回项目静态方法说明；当前未接入真实文本检索。',lambda a:{'citations':[service.METHOD]}),
}


def registry():
    return BASELINE_REGISTRY if service.backend()=='sqlite-baseline' else REGISTRY


def schemas() -> list[dict]:
    return [{"type": "function", "function": {"name": name, "description": description,
             "parameters": model.model_json_schema()}} for name, (model, description, _) in registry().items()]


def execute(name: str, arguments: dict) -> dict:
    if name not in registry():
        raise ValueError("工具未列入白名单")
    model, _, handler = registry()[name]
    return handler(model.model_validate(arguments))
