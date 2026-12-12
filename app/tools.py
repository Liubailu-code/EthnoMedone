"""One registry shared by the deterministic workflow and optional LLM."""
from typing import Literal
from contextlib import contextmanager
from contextvars import ContextVar

from pydantic import BaseModel, ConfigDict, Field, model_validator
from app import entity_details, entity_resolution, evidence, graph_analysis, hybrid_retrieval, observability, repository, retrieval, service

_observer = ContextVar("local_evaluation_tool_observer", default=None)


@contextmanager
def observe_evaluation_tools(callback):
    token = _observer.set(callback)
    try:
        yield
    finally:
        _observer.reset(token)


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
    from app import graph

    herb = graph.read("herb", herb_id=args.herb_id, context=service.context(), limit=1)
    if not herb["items"]:
        return {"error": "unknown_herb", "citations": []}
    result = service.graph_tool("compounds", {"herb_id": args.herb_id}, args.limit, read_context=herb["read_context"])
    return {**result, "herb": service.herb_detail(herb["items"][0]["item"], result)}


def graph_compare(args):
    from app import graph

    if args.first_id == args.second_id:
        raise ValueError("比较需要两个不同且存在的药材ID")
    herbs = graph.read("herb_ids", ids=[args.first_id, args.second_id], context=service.context(), limit=2)
    if len(herbs["items"]) != 2:
        raise ValueError("比较需要两个不同且存在的药材ID")
    return service.graph_tool("compare", {"first_id": args.first_id, "second_id": args.second_id},
                              args.limit, read_context=herbs["read_context"])


class ResolveEntityArgs(QueryArgs):
    entity_type: Literal["Herb", "Compound", "Target"] | None = None


class EntityProfileArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entity_type: Literal["Herb", "Compound", "Target"]
    entity_id: str = Field(pattern=r"^[HCT][0-9]{7}$")

    @model_validator(mode="after")
    def matching_type(self):
        if self.entity_type[0] != self.entity_id[0]:
            raise ValueError("entity_id must match entity_type")
        return self


_PROFILE_FIELDS = ("id", "name", "latin_name", "family", "molecular_formula",
                   "gene_symbol", "organism", "uniprot_id", "identity_level")


def _profile_fields(item):
    return {key: value[:200] if isinstance(value, str) else value
            for key in _PROFILE_FIELDS if (value := item.get(key)) is not None}


def resolve_entity(args):
    result = entity_resolution.search(args.query, args.limit, entity_type=args.entity_type, context=service.context())
    return {**result, "items": [{**row, "item": _profile_fields(row["item"])} for row in result["items"]], "citations": []}


def get_entity_profile(args):
    result = entity_details.entity(args.entity_type.lower(), args.entity_id, context=service.context())
    if result is None:
        return {"error": "unknown_entity", "citations": []}
    return {"item": _profile_fields(result["item"]), "entity_type": args.entity_type, "counts": result["counts"],
            "read_context": result["read_context"], "profile": result["profile"],
            "limitation": result["limitation"], "citations": []}


_ANALYSES = {
    "compare_many_herbs": (graph_analysis.CompareManyArgs, graph_analysis.compare_many, "共同成分"),
    "summarize_herb_targets": (graph_analysis.TargetSummaryArgs, graph_analysis.summarize_targets, "成分与靶点关联"),
}


def _analysis_receipt(name, args, result):
    ctx = result["read_context"]
    release = ctx["core_release_id"]
    arguments = args.model_dump()
    label = _ANALYSES[name][2]
    entity_id = arguments["herb_id"] if "herb_id" in arguments else arguments["herb_ids"][0]
    details = "；".join(f"{row['id']} {row.get('name') or ''}"[:140] +
                        (f"（{row['associations']} 条关联）" if "associations" in row else "") for row in result["items"])
    scope = ", ".join(arguments.get("herb_ids") or [arguments["herb_id"]])
    if arguments["source"]:
        scope += f"；来源 {arguments['source']}"
    if arguments.get("activity_type"):
        scope += f"；活性类型 {arguments['activity_type']}"
    if arguments.get("max_exact_value_nm") is not None:
        scope += f"；仅标准化精确值不超过 {arguments['max_exact_value_nm']:g} nM"
    if "distinct_targets" in result:
        source_counts = "；".join(f"{row['source'][:100]}（{row['associations']} 条关联）" for row in result["sources"])
        details = (f"涉及 {result['distinct_targets']} 个靶点和 {result['distinct_sources']} 个有记录的来源。"
                   f"靶点：{details or '无'}。来源：{source_counts or '无'}")
    return dict(id=service.pointer("a", {"name": name, "arguments": arguments, "context": ctx}),
                title="固定图聚合查询凭据",
                text=f"已发布核心版本 {release}；范围 {scope}；{label}共 {result['total']} 条。本页：{details or '无'}。数据库关联不代表临床疗效。",
                source="project-query-receipt", entity_id=entity_id, source_version=release, identity_level="not_applicable")


def _run_analysis(name, args):
    result = _ANALYSES[name][1](args, context=service.context())
    return {**result, "citations": [] if "error" in result else [_analysis_receipt(name, args, result)]}


def read_analysis_receipt(payload):
    if not isinstance(payload, dict) or set(payload) != {"name", "arguments", "context"}:
        return None
    name, ctx = payload["name"], payload["context"]
    if not isinstance(name, str) or name not in _ANALYSES:
        return None
    if (not isinstance(ctx, dict) or set(ctx) != {"core_release_id", "evidence_release_id", "identity_release_id"}
            or not ctx["core_release_id"]
            or any(value is not None and (not isinstance(value, str) or not 1 <= len(value) <= 120) for value in ctx.values())):
        return None
    model, handler, _ = _ANALYSES[name]
    args = model.model_validate(payload["arguments"])
    result = handler(args, context=ctx)
    return None if "error" in result else _analysis_receipt(name, args, {**result, "read_context": ctx})


REVIEWED_TEXT_TOOL = "search_evidence_hybrid"


class ReviewedTextArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entity_ids: list[hybrid_retrieval.EntityId] = Field(default_factory=list, max_length=8)
    doc_kinds: list[hybrid_retrieval.DocKind] = Field(default_factory=list, max_length=4)
    limit: int = Field(default=4, ge=1, le=4)


class RelationEvidenceArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    relation_id: str = Field(pattern=r"^(hc|ct):[0-9a-f]{64}$")
    after: str = Field(default="", pattern=r"^((record|aggregate|pdf-record):[0-9a-f]{64})?$")
    limit: int = Field(default=6, ge=1, le=20)


class SourceRecordArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    record_id: str = Field(pattern=r"^(record|aggregate|pdf-record):[0-9a-f]{64}$")


def _bounded_source(row):
    record = row["record"]
    return {
        "relation_id": row["assertion"]["relation_id"],
        "predicate": row["assertion"]["predicate"],
        "subject_id": row["subject_id"], "object_id": row["object_id"],
        "record": {key: record[key] for key in (
            "id", "source", "record_kind", "source_sha256", "csv_record", "end_line",
            "source_locator", "import_status", "source_record_count", "source_release_id",
        ) if key in record},
        "source_version": row["source_release"].get("version"),
        "scientific_review_status": row["assertion"].get("scientific_review_status"),
    }


def _relation_evidence(args):
    result = evidence.relation(args.relation_id, after=args.after, limit=args.limit, context=service.context())
    return {**result, "items": [_bounded_source(row) for row in result["items"]], "citations": []}


def _source_record(args):
    pinned = service.context()
    result = evidence.record(args.record_id, pinned.evidence_release_id)
    if result is None or result["core_release_id"] != pinned.core_release_id:
        return {"error": "source_record_not_found", "read_context": pinned.dict(), "citations": []}
    return {"item": _bounded_source(result), "read_context": pinned.dict(), "citations": []}


SOURCE_REGISTRY = {
    "get_relation_evidence": (RelationEvidenceArgs, "Read bounded provenance for a published relation.", _relation_evidence),
    "verify_source_record": (SourceRecordArgs, "Read a source record in the pinned published evidence version.", _source_record),
}


REGISTRY = {
    'search_herbs':(QueryArgs,'按主名、别名或业务 ID 解析药材；歧义必须澄清。',lambda a:{**service.search(a.query,a.limit),'citations':[]}),
    'get_compounds':(HerbArgs,'固定版本查询药材成分与总数。',graph_compounds),
    'compare_herbs':(CompareArgs,'固定版本精确计算共同成分。',graph_compare),
    'get_targets':(PathArgs,'受限两跳靶点路径，保持来源聚合语义。',lambda a:service.graph_tool('paths',{'herb_id':a.herb_id,'source':a.source},a.limit)),
    'reverse_target':(TargetArgs,'靶点经成分反向关联药材。',lambda a:service.graph_tool('reverse_target',{'target_id':a.target_id,'source':a.source},a.limit)),
    'reverse_compound':(CompoundArgs,'成分反向关联药材。',lambda a:service.graph_tool('reverse_compound',{'compound_id':a.compound_id},a.limit)),
    'search_evidence':(QueryArgs,'仅返回项目静态方法说明；当前未接入真实文本检索。',lambda a:{'citations':[service.METHOD]}),
    'resolve_entity':(ResolveEntityArgs,'按名称或业务 ID 解析药材、成分和靶点；返回候选，歧义须澄清。',resolve_entity),
    'get_entity_profile':(EntityProfileArgs,'按业务 ID 获取精简实体档案及关系计数。',get_entity_profile),
    'compare_many_herbs':(graph_analysis.CompareManyArgs,'求 2–5 味药材的全部共同成分；来源条件须为每味药材各自满足。',lambda a:_run_analysis("compare_many_herbs",a)),
    'summarize_herb_targets':(graph_analysis.TargetSummaryArgs,'在图内按靶点和来源统计去重关联；可按活性类型及标准化精确值筛选。',lambda a:_run_analysis("summarize_herb_targets",a)),
}


def registry(*, reviewed_text=None, source_records=False):
    if service.backend() == "sqlite-baseline":
        return BASELINE_REGISTRY
    available = {**REGISTRY, **SOURCE_REGISTRY} if source_records else REGISTRY
    if reviewed_text is None:
        return available
    return {**available, REVIEWED_TEXT_TOOL: (
        ReviewedTextArgs, "在本次固定发布版中查找原始用户问题的已审核文本；可限定已确认的实体 ID 和来源类型。"
        "有调用方提供的向量时执行混合检索，否则使用词法检索。", reviewed_text)}


def schemas(*, reviewed_text=None, source_records=False) -> list[dict]:
    return [{"type": "function", "function": {"name": name, "description": description,
             "parameters": model.model_json_schema()}}
            for name, (model, description, _) in registry(reviewed_text=reviewed_text, source_records=source_records).items()]


def execute(name: str, arguments: dict, *, reviewed_text=None, source_records=False) -> dict:
    available = registry(reviewed_text=reviewed_text, source_records=source_records)
    if name not in available:
        raise ValueError("工具未列入白名单")
    model, _, handler = available[name]
    with observability.span("tool.execute", "tool", tool=name) as note:
        args = model.model_validate(arguments)
        if name in SOURCE_REGISTRY and service.context() is None:
            with service.request_scope():
                result = handler(args)
        else:
            result = handler(args)
        if (observer := _observer.get()) is not None:
            observer(name, args, result)
        note(citation_count=len(result.get("citations", [])), status="error" if "error" in result else "ok")
        return result
