from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app import entity_resolution, graph, graph_analysis, service
from app import evidence as graph_evidence
from app.dependencies import pagination_context, read_versions
from app.routers.system import cached

router = APIRouter()


@router.get("/api/graph/resolve")
def resolve_entity(
    q: str = Query(min_length=1, max_length=300),
    limit: int = Query(default=20, ge=1, le=100),
    entity_type: Literal["Herb", "Compound", "Target"] | None = None,
    ctx: dict = Depends(read_versions),
):
    return entity_resolution.search(q, limit, entity_type=entity_type, context=ctx)


@router.get("/api/graph/targets/{target_id}/herbs")
def graph_reverse_target(
    target_id: str,
    after: str = Query(default="", max_length=300),
    source: str = Query(default="", max_length=100),
    limit: int = Query(default=20, ge=1, le=100),
    ctx: dict = Depends(read_versions),
):
    return graph.read(
        "reverse_target",
        target_id=target_id,
        after=after,
        source=source,
        limit=limit,
        context=pagination_context(after, ctx),
    )


@router.get("/api/graph/herbs/{herb_id}/subgraph")
def local_graph(
    herb_id: str,
    node_limit: int = Query(default=80, ge=3, le=80),
    edge_limit: int = Query(default=150, ge=2, le=150),
    source: str = Query(default="", max_length=100),
    ctx: dict = Depends(read_versions),
):
    from app.subgraph import local

    return local(herb_id, context=ctx, node_limit=node_limit, edge_limit=edge_limit, source=source)


@router.get("/api/graph/entities/{entity_type}/{entity_id}")
def graph_entity_detail(
    entity_type: Literal["herb", "compound", "target"],
    entity_id: str,
    profile_release_id: str | None = Query(default=None, max_length=120),
    ctx: dict = Depends(read_versions),
):
    from app.entity_details import entity

    result = entity(entity_type, entity_id, context=ctx, profile_release_id=profile_release_id)
    if result is None:
        raise HTTPException(404, "当前指定图版本未收录该实体")
    return {**result, "backend": "neo4j"}


@router.get("/api/entities/{entity_type}/{entity_id}")
def entity_detail(
    entity_type: Literal["herb", "compound", "target"],
    entity_id: str,
    profile_release_id: str | None = Query(default=None, max_length=120),
    ctx: dict = Depends(read_versions),
):
    if service.backend() == "sqlite-baseline":
        from app.entity_details import baseline

        result = baseline(entity_type, entity_id)
        if result is None:
            raise HTTPException(404, "当前历史子集未收录该实体")
        if service.snapshot_kind() == "synthetic":
            return {**result, "data_mode": "synthetic", "limitation": "合成演示数据，仅用于测试检索功能。"}
        return result
    return graph_entity_detail(entity_type, entity_id, profile_release_id, ctx)


@router.get("/api/compounds/{compound_id}")
def compound_detail(compound_id: str, ctx: dict = Depends(read_versions)):
    return entity_detail("compound", compound_id, None, ctx)


@router.get("/api/graph/compounds/{compound_id}/targets")
def compound_targets(
    compound_id: str,
    after: str = Query(default="", max_length=300),
    limit: int = Query(default=20, ge=1, le=100),
    ctx: dict = Depends(read_versions),
):
    return graph.read(
        "compound_targets", compound_id=compound_id, after=after, limit=limit, context=pagination_context(after, ctx)
    )


@router.get("/api/graph/status")
def graph_status(request: Request):
    return cached(request, "graph", graph.status)


@router.get("/api/graph/herbs")
def graph_herbs(
    q: str = Query(default="", max_length=120),
    limit: int = Query(default=20, ge=1, le=100),
    ctx: dict = Depends(read_versions),
):
    return entity_resolution.search(q.strip(), limit, entity_type="Herb", context=ctx)


@router.get("/api/graph/herbs/{herb_id}/compounds")
def graph_compounds(
    herb_id: str,
    after: str = Query(default="", max_length=100),
    limit: int = Query(default=20, ge=1, le=100),
    ctx: dict = Depends(read_versions),
):
    return graph.read("compounds", herb_id=herb_id, after=after, limit=limit, context=pagination_context(after, ctx))


@router.get("/api/graph/compare")
def graph_compare(
    first_id: str = Query(pattern=r"^H\d{7}$"),
    second_id: str = Query(pattern=r"^H\d{7}$"),
    after: str = Query(default="", max_length=100),
    limit: int = Query(default=20, ge=1, le=100),
    ctx: dict = Depends(read_versions),
):
    if first_id == second_id:
        raise HTTPException(422, "比较需要两个不同药材ID")
    return graph.read(
        "compare",
        first_id=first_id,
        second_id=second_id,
        after=after,
        limit=limit,
        context=pagination_context(after, ctx),
    )


def _analysis_response(result):
    # The tool and MCP callers keep their domain errors. HTTP clients also
    # receive a non-success status and a localized message for display.
    if result.get("error") == "unknown_herb":
        return JSONResponse({**result, "detail": "当前发布版本未收录指定药材，请核对药材 ID。"}, status_code=404)
    return result


def _analysis_error(code, message):
    return JSONResponse({"error": code, "detail": message}, status_code=422)


_ANALYSIS_RESPONSES = {
    404: {"description": "指定药材未收录，返回 unknown_herb 及固定版本信息。"},
    409: {"description": "发布版本不存在或不兼容。"},
    422: {"description": "查询参数无效。"},
}


@router.get("/api/graph/compare-many", responses=_ANALYSIS_RESPONSES)
def graph_compare_many(
    herb_ids: list[str] = Query(min_length=2, max_length=5),
    source: str = Query(default="", max_length=100),
    limit: int = Query(default=20, ge=1, le=20),
    ctx: dict = Depends(read_versions),
):
    try:
        args = graph_analysis.CompareManyArgs(herb_ids=herb_ids, source=source, limit=limit)
    except ValidationError:
        if len(set(herb_ids)) != len(herb_ids):
            return _analysis_error("duplicate_herb", "药材 ID 重复，请选择不同的药材。")
        return _analysis_error("invalid_herb_id", "请使用药材 ID，每项由 H 和 7 位数字组成。")
    return _analysis_response(graph_analysis.compare_many(args, context=ctx))


@router.get("/api/graph/target-summary", responses=_ANALYSIS_RESPONSES)
def graph_target_summary(
    herb_id: str = Query(max_length=100),
    source: str = Query(default="", max_length=100),
    activity_type: str = Query(default="", max_length=100),
    max_exact_value_nm: float | None = Query(default=None, gt=0),
    limit: int = Query(default=20, ge=1, le=20),
    ctx: dict = Depends(read_versions),
):
    try:
        args = graph_analysis.TargetSummaryArgs(
            herb_id=herb_id,
            source=source,
            activity_type=activity_type,
            max_exact_value_nm=max_exact_value_nm,
            limit=limit,
        )
    except ValidationError as exc:
        if any(error["loc"] == ("herb_id",) for error in exc.errors()):
            return _analysis_error("invalid_herb_id", "请使用药材 ID，由 H 和 7 位数字组成。")
        if max_exact_value_nm is not None and not activity_type.strip():
            return _analysis_error("missing_activity_type", "设置数值阈值时必须同时指定活性类型。")
        return _analysis_error("invalid_activity_threshold", "活性阈值必须是大于零的有限数值。")
    return _analysis_response(graph_analysis.summarize_targets(args, context=ctx))


@router.get("/api/graph/compounds/{compound_id}/herbs")
def graph_reverse(
    compound_id: str,
    after: str = Query(default="", max_length=100),
    limit: int = Query(default=20, ge=1, le=100),
    ctx: dict = Depends(read_versions),
):
    return graph.read(
        "reverse_compound", compound_id=compound_id, after=after, limit=limit, context=pagination_context(after, ctx)
    )


@router.get("/api/graph/herbs/{herb_id}/paths")
def graph_paths(
    herb_id: str,
    after: str = Query(default="", max_length=300),
    source: str = Query(default="", max_length=100),
    limit: int = Query(default=20, ge=1, le=100),
    ctx: dict = Depends(read_versions),
):
    return {
        **graph.read(
            "paths", herb_id=herb_id, after=after, source=source, limit=limit, context=pagination_context(after, ctx)
        ),
        "limitation": "数据库关联路径；来源卡保留数据定位与聚合口径，不代表因果机制或单次实验。",
    }


@router.get("/api/graph/relations/{relation_id}/evidence")
def graph_relation_evidence(
    relation_id: str,
    after: str = Query(default="", max_length=120),
    limit: int = Query(default=20, ge=1, le=100),
    ctx: dict = Depends(read_versions),
):
    return graph_evidence.relation(relation_id, context=pagination_context(after, ctx), after=after, limit=limit)


@router.get("/api/graph/evidence/{record_id}")
def graph_record_evidence(record_id: str, release_id: str = Query(min_length=1, max_length=120)):
    result = graph_evidence.record(record_id, release_id)
    if result is None:
        raise HTTPException(404, "未找到指定已发布证据版本中的记录")
    return result


@router.get("/api/search")
def search(
    q: str = Query(default="", max_length=120),
    limit: int = Query(default=8, ge=1, le=20),
    ctx: dict = Depends(read_versions),
):
    with service.request_scope(ctx):
        return service.search(q.strip(), limit)


@router.get("/api/herbs/{herb_id}")
def herb(herb_id: str, ctx: dict = Depends(read_versions)):
    with service.request_scope(ctx):
        result = service.herb(herb_id)
    if result is None:
        raise HTTPException(404, "未找到当前快照药材")
    return result


@router.get("/api/evidence/{evidence_id:path}")
def evidence(evidence_id: str):
    result = service.get_evidence(evidence_id)
    if result is None:
        raise HTTPException(404, "未找到证据")
    return result
