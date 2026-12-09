import asyncio
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Header, Query, Request, Depends
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError
from starlette.concurrency import run_in_threadpool

from app import agent, repository, retrieval, graph, service, entity_resolution, evidence as graph_evidence
from app.config import ROOT, llm_configured
from app.audit import AuditStore, AuditUnavailable
from app.corpus import SOURCE_SUFFIXES
from app.interactive_agent import InteractiveResearchAgent, langgraph_available
from app.model_adapter import close_shared_model_adapters
from app import hybrid_retrieval, report_draft
from app.workflows import IngestionWorkflow, ReportDraftMode, ReportTextMode, ResearchReportWorkflow, WorkflowConflict, WorkflowError


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=2, max_length=1000)
    mode: Literal["offline", "llm", "auto"] = "offline"
    top_k: int = Field(default=6, ge=1, le=20)


class ResearchRequest(AskRequest):
    query_embedding: hybrid_retrieval.QueryEmbedding | None = None
    text_release_id: hybrid_retrieval.TextId | None = None


class ResearchWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=2, max_length=2000)
    subjects: list[str] = Field(default_factory=list, max_length=5)
    operation_key: str | None = Field(default=None, max_length=200)
    include_reviewed_text: StrictBool = False
    text_mode: ReportTextMode = "lexical"
    draft_mode: ReportDraftMode = "deterministic"


class WorkflowResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    clarification: list[str] = Field(default_factory=list, max_length=5)


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reviewer: str = Field(min_length=1, max_length=120)
    content_hash: str | None = Field(default=None, max_length=128)
    reason: str | None = Field(default=None, max_length=500)


class ReportApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reviewer: str = Field(min_length=1, max_length=120)
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class ReportRejectionRequest(ReportApprovalRequest):
    reason: str = Field(min_length=1, max_length=500)


audit_store = AuditStore.from_env()
report_workflow = ResearchReportWorkflow(audit_store)
ingestion_workflow = IngestionWorkflow(audit_store if audit_store.backend == "sqlite" else None)


@asynccontextmanager
async def lifespan(app):
    yield
    close_shared_model_adapters()
    audit_store.close()
    graph.close()


app = FastAPI(title="EthnoMedOne", version="0.1.0", lifespan=lifespan)


@app.middleware("http")
async def local_headers(request: Request, call_next):
    # Local portfolio app: reject unexpectedly large bodies before JSON parsing.
    try:
        length = int(request.headers.get("content-length", "0"))
    except ValueError:
        return JSONResponse({"detail": "Invalid content length"}, status_code=400)
    max_body = 131_072 if request.method == "POST" and request.url.path in {"/api/retrieve", "/api/research"} else 16_384
    if length > max_body:
        return JSONResponse({"detail": "Request body too large"}, status_code=413)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    if request.url.path not in ("/docs", "/redoc", "/docs/oauth2-redirect"):
        response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data: blob:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'"
    return response


@app.exception_handler(FileNotFoundError)
async def missing_snapshot(request, exc):
    return JSONResponse({"detail": "数据快照未构建，请运行 scripts/extract_snapshot.py 或 scripts/create_demo.py。"}, status_code=503)


@app.exception_handler(graph.GraphUnavailable)
async def graph_unavailable(request, exc):
    return JSONResponse({"detail":str(exc),"ready":False,"status":"unavailable","backend":"neo4j"},status_code=503)


@app.exception_handler(AuditUnavailable)
async def audit_unavailable(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=503)


from app.read_context import InvalidContext


@app.exception_handler(InvalidContext)
async def invalid_context(request, exc):
    return JSONResponse({'detail':str(exc)},status_code=409)


def read_versions(core_release_id: str | None = Query(default=None,max_length=120),
        evidence_release_id: str | None = Query(default=None,max_length=120),
        identity_release_id: str | None = Query(default=None,max_length=120)):
    return dict(core_release_id=core_release_id,evidence_release_id=evidence_release_id,identity_release_id=identity_release_id)


def pagination_context(after,ctx):
    if after and (not ctx.get('core_release_id') or not ctx.get('evidence_release_id')):
        raise HTTPException(422,'续页必须携带首次响应的核心与证据版本。')
    return ctx


@app.get('/api/ready')
def readiness():
    if service.backend()=='sqlite-baseline':
        service.stats()
        return {'ready':True,'backend':'sqlite-baseline','data_mode':'historical-subset','capabilities':{'core_graph':False,'vector':False}}
    result=graph.status()
    return JSONResponse(result,status_code=200 if result['ready'] else 503)


@app.get('/api/graph/resolve')
def resolve_entity(q: str = Query(min_length=1,max_length=300),limit: int = Query(default=20,ge=1,le=100),
        entity_type: Literal['Herb','Compound','Target'] | None = None,ctx: dict = Depends(read_versions)):
    return entity_resolution.search(q,limit,entity_type=entity_type,context=ctx)


@app.get('/api/graph/targets/{target_id}/herbs')
def graph_reverse_target(target_id: str,after: str = Query(default='',max_length=300),source: str = Query(default='',max_length=100),
        limit: int = Query(default=20,ge=1,le=100),ctx: dict = Depends(read_versions)):
    return graph.read('reverse_target',target_id=target_id,after=after,source=source,limit=limit,context=pagination_context(after,ctx))


@app.get('/api/graph/herbs/{herb_id}/subgraph')
def local_graph(herb_id: str,node_limit: int = Query(default=80,ge=3,le=80),edge_limit: int = Query(default=150,ge=2,le=150),
        source: str = Query(default='',max_length=100),ctx: dict = Depends(read_versions)):
    from app.subgraph import local
    return local(herb_id,context=ctx,node_limit=node_limit,edge_limit=edge_limit,source=source)


@app.get('/api/graph/entities/{entity_type}/{entity_id}')
def graph_entity_detail(entity_type: Literal['herb','compound','target'],entity_id: str,
        profile_release_id: str | None = Query(default=None,max_length=120),ctx: dict = Depends(read_versions)):
    from app.entity_details import entity
    result=entity(entity_type,entity_id,context=ctx,profile_release_id=profile_release_id)
    if result is None:raise HTTPException(404,'当前指定图版本未收录该实体')
    return {**result,'backend':'neo4j'}


@app.get('/api/entities/{entity_type}/{entity_id}')
def entity_detail(entity_type: Literal['herb','compound','target'],entity_id: str,
        profile_release_id: str | None = Query(default=None,max_length=120),ctx: dict = Depends(read_versions)):
    if service.backend()=='sqlite-baseline':
        from app.entity_details import baseline
        result=baseline(entity_type,entity_id)
        if result is None:raise HTTPException(404,'当前历史子集未收录该实体')
        return result
    return graph_entity_detail(entity_type,entity_id,profile_release_id,ctx)


@app.get('/api/compounds/{compound_id}')
def compound_detail(compound_id: str,ctx: dict = Depends(read_versions)):
    return entity_detail('compound',compound_id,None,ctx)


@app.get('/api/graph/compounds/{compound_id}/targets')
def compound_targets(compound_id: str,after: str = Query(default='',max_length=300),
        limit: int = Query(default=20,ge=1,le=100),ctx: dict = Depends(read_versions)):
    return graph.read('compound_targets',compound_id=compound_id,after=after,limit=limit,context=pagination_context(after,ctx))


@app.get("/api/graph/status")
def graph_status():
    return graph.status()


@app.get("/api/graph/herbs")
def graph_herbs(q: str = Query(default="", max_length=120), limit: int = Query(default=20, ge=1, le=100), ctx: dict = Depends(read_versions)):
    return entity_resolution.search(q.strip(),limit,entity_type="Herb",context=ctx)


@app.get("/api/graph/herbs/{herb_id}/compounds")
def graph_compounds(herb_id: str, after: str = Query(default="", max_length=100), limit: int = Query(default=20, ge=1, le=100), ctx: dict = Depends(read_versions)):
    return graph.read("compounds", herb_id=herb_id, after=after, limit=limit,context=pagination_context(after,ctx))


@app.get("/api/graph/compare")
def graph_compare(first_id: str = Query(pattern=r"^H\d{7}$"), second_id: str = Query(pattern=r"^H\d{7}$"), after: str = Query(default="",max_length=100), limit: int = Query(default=20, ge=1, le=100), ctx: dict = Depends(read_versions)):
    if first_id == second_id:
        raise HTTPException(422, "比较需要两个不同药材ID")
    return graph.read("compare", first_id=first_id, second_id=second_id,after=after,limit=limit,context=pagination_context(after,ctx))


@app.get("/api/graph/compounds/{compound_id}/herbs")
def graph_reverse(compound_id: str, after: str = Query(default="", max_length=100), limit: int = Query(default=20, ge=1, le=100), ctx: dict = Depends(read_versions)):
    return graph.read("reverse_compound", compound_id=compound_id, after=after, limit=limit,context=pagination_context(after,ctx))


@app.get("/api/graph/herbs/{herb_id}/paths")
def graph_paths(herb_id: str,after: str = Query(default="",max_length=300),source: str = Query(default="",max_length=100), limit: int = Query(default=20, ge=1, le=100), ctx: dict = Depends(read_versions)):
    return {**graph.read("paths", herb_id=herb_id,after=after,source=source,limit=limit,context=pagination_context(after,ctx)),
            "limitation": "数据库关联路径；来源卡保留数据定位与聚合口径，不代表因果机制或单次实验。"}


@app.get("/api/graph/relations/{relation_id}/evidence")
def graph_relation_evidence(relation_id: str,after: str = Query(default='',max_length=120),
        limit: int = Query(default=20,ge=1,le=100),ctx: dict = Depends(read_versions)):
    return graph_evidence.relation(relation_id,context=pagination_context(after,ctx),after=after,limit=limit)


@app.get("/api/graph/evidence/{record_id}")
def graph_record_evidence(record_id: str, release_id: str = Query(min_length=1, max_length=120)):
    result = graph_evidence.record(record_id, release_id)
    if result is None:
        raise HTTPException(404, "未找到指定已发布证据版本中的记录")
    return result


@app.get("/api/health")
def health():
    return {"status": "ok", "version": "0.1.0"}


@app.get("/api/stats")
def stats():
    data=service.stats()
    model = llm_configured()
    return {**data,"capabilities":{**data["capabilities"],"llm":model,"research_llm":model and langgraph_available()}}


@app.get("/api/search")
def search(q: str = Query(default="", max_length=120), limit: int = Query(default=8, ge=1, le=20),ctx: dict = Depends(read_versions)):
    with service.request_scope(ctx):
        return service.search(q.strip(), limit)


@app.get("/api/herbs/{herb_id}")
def herb(herb_id: str,ctx: dict = Depends(read_versions)):
    with service.request_scope(ctx):
        result = service.herb(herb_id)
    if result is None:
        raise HTTPException(404, "未找到当前快照药材")
    return result


@app.get("/api/evidence/{evidence_id:path}")
def evidence(evidence_id: str):
    result = service.get_evidence(evidence_id)
    if result is None:
        raise HTTPException(404, "未找到证据")
    return result


@app.get("/api/retrieve")
def retrieve(q: str = Query(min_length=1, max_length=300), limit: int = Query(default=6, ge=1, le=20),
             entity_ids: list[hybrid_retrieval.EntityId] = Query(default=[], max_length=8),
             doc_kinds: list[hybrid_retrieval.DocKind] = Query(default=[], max_length=3),
             text_release_id: hybrid_retrieval.TextId | None = None, include_graph_context: bool = False,
             ctx: dict = Depends(read_versions)):
    if hybrid_retrieval.enabled() and service.backend() == "neo4j":
        try:
            args = hybrid_retrieval.RetrievalRequest(query=q, limit=limit, entity_ids=entity_ids,
                                                    doc_kinds=doc_kinds, text_release_id=text_release_id,
                                                    include_graph_context=include_graph_context)
        except ValidationError as exc:
            raise HTTPException(422, "Invalid text retrieval arguments") from exc
        return _retrieve_reviewed(args, ctx)
    if entity_ids or doc_kinds or text_release_id or include_graph_context:
        raise HTTPException(409, "Graph filters require enabled Neo4j text retrieval")
    if service.backend()=='sqlite-baseline':return {"items": retrieval.search(q, limit), "strategy": "bm25-char-bigram",'backend':'sqlite-baseline'}
    return {'items':[service.METHOD] if any(w in q for w in ('身份','InChIKey','方法','来源')) else [],'strategy':'static-project-method-only','text_retrieval_available':False}


def _retrieve_reviewed(args, ctx):
    try:
        return hybrid_retrieval.search(args, context=ctx)
    except hybrid_retrieval.RetrievalUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc


@app.post("/api/retrieve")
def retrieve_reviewed(body: hybrid_retrieval.RetrievalRequest, ctx: dict = Depends(read_versions)):
    if not hybrid_retrieval.enabled() or service.backend() != "neo4j":
        raise HTTPException(409, "Neo4j text retrieval is not enabled")
    return _retrieve_reviewed(body, ctx)


@app.post("/api/ask")
def ask(body: AskRequest):
    if not body.question.strip():
        raise HTTPException(422, "请输入问题")
    return agent.ask(body.question.strip(), body.mode, body.top_k)


@app.post("/api/research")
def research(body: ResearchRequest, ctx: dict = Depends(read_versions)):
    """Run the upgraded controlled Agent while retaining /api/ask compatibility."""
    run_id = uuid.uuid4().hex
    try:
        result = InteractiveResearchAgent().run(body.question.strip(), mode=body.mode, top_k=body.top_k, run_id=run_id,
                                                query_embedding=body.query_embedding,
                                                text_release_id=body.text_release_id,
                                                read_context={key: value for key, value in ctx.items() if value})
    except InvalidContext:
        audit_store.record_research({"run_id": run_id, "mode": body.mode, "status": "refused", "degraded": False,
                                     "guard": {"category": "context", "reason": "invalid_context"}})
        raise
    audit_store.record_research(result)
    if (result.get("status") == "refused" and result.get("guard", {}).get("category") == "availability"
            and result.get("guard", {}).get("reason") != "judge_unavailable"):
        raise HTTPException(503, result.get("answer") or "研究服务暂时不可用")
    return result


@app.post("/api/workflows/reports")
def start_report(body: ResearchWorkflowRequest):
    try:
        engine = os.getenv("ETHNOMED_REPORT_ENGINE", "deterministic")
        if engine not in {"deterministic", "langgraph"}:
            raise AuditUnavailable("Invalid ETHNOMED_REPORT_ENGINE configuration")
        state = report_workflow.start(body.question, subjects=body.subjects, operation_key=body.operation_key, engine=engine,
                                      include_reviewed_text=body.include_reviewed_text, text_mode=body.text_mode,
                                      draft_mode=body.draft_mode)
        if state["status"] == "planning" and report_workflow.report_engine(state) == "deterministic" and not body.include_reviewed_text:
            return report_workflow.advance(state["run_id"])
        return state
    except (graph.GraphUnavailable, hybrid_retrieval.RetrievalUnavailable, report_draft.DraftUnavailable) as exc:
        raise HTTPException(503, str(exc)) from exc
    except WorkflowConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except WorkflowError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/workflows/reports/options")
def report_options():
    modes = report_workflow.reviewed_text_modes()
    return {"reviewed_text_enabled": bool(modes), "reviewed_text_modes": modes,
            "llm_draft_enabled": report_workflow.llm_draft_available(os.getenv("ETHNOMED_REPORT_ENGINE", "deterministic"))}


@app.get("/api/workflows/reports/{run_id}")
def report_status(run_id: str):
    state = report_workflow.get(run_id)
    if state is None:
        raise HTTPException(404, "未找到报告工作流")
    return state


@app.post("/api/workflows/reports/{run_id}/resume")
def resume_report(run_id: str, body: WorkflowResumeRequest):
    try:
        return report_workflow.request_resume(run_id, clarification=body.clarification or None)
    except (graph.GraphUnavailable, hybrid_retrieval.RetrievalUnavailable, report_draft.DraftUnavailable) as exc:
        raise HTTPException(503, str(exc)) from exc
    except WorkflowConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except WorkflowError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/workflows/reports/{run_id}/retry-draft")
def retry_report_draft(run_id: str):
    """Requeue a transient draft-provider failure under the existing scope approval."""
    try:
        return report_workflow.retry_draft(run_id)
    except WorkflowConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except WorkflowError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/workflows/reports/{run_id}/cancel")
def cancel_report(run_id: str):
    try:
        state = report_workflow.cancel(run_id)
    except WorkflowConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    if state is None:
        raise HTTPException(404, "未找到报告工作流")
    return state


@app.post("/api/workflows/reports/{run_id}/scope-approval")
def approve_report_scope(run_id: str, body: ReportApprovalRequest):
    try:
        return report_workflow.approve_scope(run_id, reviewer=body.reviewer, content_hash=body.content_hash)
    except WorkflowConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except WorkflowError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/workflows/reports/{run_id}/final-approval")
def approve_report_final(run_id: str, body: ReportApprovalRequest):
    try:
        return report_workflow.approve_final(run_id, reviewer=body.reviewer, content_hash=body.content_hash)
    except WorkflowConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except WorkflowError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/workflows/reports/{run_id}/{gate}-rejection")
def reject_report(run_id: str, gate: Literal["scope", "final"], body: ReportRejectionRequest):
    try:
        return report_workflow.reject(run_id, gate=gate, reviewer=body.reviewer,
                                      content_hash=body.content_hash, reason=body.reason)
    except WorkflowConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except WorkflowError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/workflows/{run_id}/events")
def workflow_events(run_id: str, after: int = Query(default=0, ge=0), limit: int = Query(default=200, ge=1, le=1000)):
    store, _ = _event_run(run_id)
    return {"events": store.replay_events(run_id, after=after, limit=limit)}


def _event_run(run_id: str) -> tuple[AuditStore, dict]:
    row = audit_store.get_run(run_id)
    if row:
        return audit_store, row
    local_store = ingestion_workflow.store
    if local_store is not audit_store:
        row = local_store.get_run(run_id)
        if row and row["workflow"] == ingestion_workflow.name:
            return local_store, row
    raise HTTPException(404, "未找到工作流记录")


_EVENT_BATCH = 200
_EVENT_POLL_SECONDS = 1
_EVENT_HEARTBEAT_SECONDS = 10
_EVENT_WINDOW_SECONDS = 30


@app.get("/api/workflows/{run_id}/events/stream")
def workflow_event_stream(run_id: str, after: int = Query(default=0, ge=0, le=2**63 - 1),
                          last_event_id: int | None = Header(default=None, ge=0, le=2**63 - 1),
                          follow: bool = True):
    store, row = _event_run(run_id)
    follow = follow and row["workflow"] == report_workflow.name

    async def stream():
        cursor = max(after, last_event_id or 0)
        expires = time.monotonic() + _EVENT_WINDOW_SECONDS
        heartbeat = time.monotonic() + _EVENT_HEARTBEAT_SECONDS
        while True:
            # A terminal status observed before replay guarantees its event is already committed.
            status = await run_in_threadpool(store.run_status, run_id) if follow else None
            events = await run_in_threadpool(store.replay_events, run_id, cursor, _EVENT_BATCH)
            for event in events:
                cursor = event["sequence"]
                yield f"id: {cursor}\nevent: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
            now = time.monotonic()
            if now >= expires:
                return
            if len(events) == _EVENT_BATCH:
                continue
            if not follow or status is None or status in report_workflow.terminal:
                return
            if events:
                heartbeat = now + _EVENT_HEARTBEAT_SECONDS
            elif now >= heartbeat:
                yield ": keep-alive\n\n"
                heartbeat = now + _EVENT_HEARTBEAT_SECONDS
            await asyncio.sleep(min(_EVENT_POLL_SECONDS, expires - now))

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


class IngestionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_path: str = Field(min_length=1, max_length=500)
    operation_key: str | None = Field(default=None, max_length=200)


def _ingestion_root() -> Path:
    configured = os.getenv("ETHNOMED_INGEST_ROOT")
    if not configured:
        raise HTTPException(404, "Local corpus staging is disabled")
    return Path(configured).expanduser().resolve()


def _ingestion_summary(state: dict) -> dict:
    chunks = state.get("chunks", [])
    return {
        "run_id": state["run_id"], "status": state["status"],
        "chunk_count": len(chunks),
        "restricted_chunk_count": sum(chunk.get("safety_class") == "clinical_restricted" for chunk in chunks),
        "content_hash": state.get("content_hash"),
    }


@app.post("/api/workflows/ingest/stage")
def stage_ingestion(body: IngestionRequest):
    root = _ingestion_root()
    source = Path(body.source_path)
    if source.anchor:
        raise HTTPException(422, "Use a path relative to the configured corpus directory")
    try:
        path = (root / source).resolve(strict=True)
        if (not path.is_relative_to(root) or path.suffix.lower() not in SOURCE_SUFFIXES
                or not path.is_file() or path.stat().st_size > 16 * 1024 * 1024):
            raise HTTPException(422, "Source must be a supported local corpus file of at most 16 MiB")
    except (OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(422, "Unable to open the local corpus source") from exc
    try:
        return _ingestion_summary(ingestion_workflow.stage(path, operation_key=body.operation_key))
    except (WorkflowError, OSError) as exc:
        raise HTTPException(422, "Unable to stage the local corpus source") from exc


@app.post("/api/workflows/ingest/{run_id}/approval")
def approve_ingestion(run_id: str, body: ApprovalRequest):
    _ingestion_root()
    try:
        if body.reason:
            return _ingestion_summary(ingestion_workflow.reject(run_id, reviewer=body.reviewer, reason=body.reason))
        return _ingestion_summary(ingestion_workflow.approve(run_id, reviewer=body.reviewer))
    except WorkflowError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/runs/{run_id}")
def get_run(run_id: str):
    result = agent.load_run(run_id)
    if result is None:
        raise HTTPException(404, "未找到工作流记录")
    return result


app.mount("/", StaticFiles(directory=ROOT / "web", html=True), name="web")
