import time
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app import agent, hybrid_retrieval, interactive_agent, query_embeddings, retrieval, service
from app.access import research_capacity
from app.dependencies import AuditDep, read_versions
from app.read_context import InvalidContext
from app.guards import inspect_input, inspect_online_input

router = APIRouter()


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=2, max_length=1000)
    mode: Literal["offline", "llm", "auto"] = "offline"
    top_k: int = Field(default=6, ge=1, le=20)


class ResearchRequest(AskRequest):
    query_embedding: hybrid_retrieval.QueryEmbedding | None = None
    text_release_id: hybrid_retrieval.TextId | None = None


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category: Literal["entity_mismatch", "source_error", "answer_incomplete", "other"]
    message: str = Field(min_length=1, max_length=500)
    target_id: str | None = Field(default=None, max_length=300)
    run_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    read_context: dict[str, str] = Field(default_factory=dict)


@router.get("/api/retrieve")
def retrieve(
    q: str = Query(min_length=1, max_length=300),
    limit: int = Query(default=6, ge=1, le=20),
    entity_ids: list[hybrid_retrieval.EntityId] = Query(default=[], max_length=8),
    doc_kinds: list[hybrid_retrieval.DocKind] = Query(default=[], max_length=3),
    text_release_id: hybrid_retrieval.TextId | None = None,
    include_graph_context: bool = False,
    ctx: dict = Depends(read_versions),
):
    if hybrid_retrieval.enabled() and service.backend() == "neo4j":
        try:
            args = hybrid_retrieval.RetrievalRequest(
                query=q,
                limit=limit,
                entity_ids=entity_ids,
                doc_kinds=doc_kinds,
                text_release_id=text_release_id,
                include_graph_context=include_graph_context,
            )
        except ValidationError as exc:
            raise HTTPException(422, "Invalid text retrieval arguments") from exc
        return _retrieve_reviewed(args, ctx)
    if entity_ids or doc_kinds or text_release_id or include_graph_context:
        raise HTTPException(409, "Graph filters require enabled Neo4j text retrieval")
    if service.backend() == "sqlite-baseline":
        return {"items": retrieval.search(q, limit), "strategy": "bm25-char-bigram", "backend": "sqlite-baseline"}
    return {
        "items": [service.METHOD] if any(w in q for w in ("身份", "InChIKey", "方法", "来源")) else [],
        "strategy": "static-project-method-only",
        "text_retrieval_available": False,
    }


def _retrieve_reviewed(args, ctx):
    try:
        return hybrid_retrieval.search(args, context=ctx)
    except hybrid_retrieval.RetrievalUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc


@router.post("/api/retrieve")
def retrieve_reviewed(body: hybrid_retrieval.RetrievalRequest, ctx: dict = Depends(read_versions)):
    if not hybrid_retrieval.enabled() or service.backend() != "neo4j":
        raise HTTPException(409, "Neo4j text retrieval is not enabled")
    return _retrieve_reviewed(body, ctx)


@router.post("/api/ask", dependencies=[Depends(research_capacity)])
def ask(body: AskRequest, audit_store: AuditDep, ctx: dict = Depends(read_versions)):
    if not body.question.strip():
        raise HTTPException(422, "请输入问题")
    with service.request_scope({key: value for key, value in ctx.items() if value} or None):
        result = agent.ask(body.question.strip(), body.mode, body.top_k)
    audit_store.record_research(result)
    return result


@router.post("/api/research", dependencies=[Depends(research_capacity)])
def research(request: Request, body: ResearchRequest, audit_store: AuditDep, ctx: dict = Depends(read_versions)):
    """Run the upgraded controlled Agent while retaining /api/ask compatibility."""
    run_id = uuid.uuid4().hex
    runner = request.app.state.research_agent
    query_embedding = body.query_embedding
    # The browser sends the bounded research question only. When reviewed text
    # and the external encoder are enabled, encode that question at the server
    # boundary so callers cannot inject source text into the embedding service.
    if (query_embedding is None and body.mode != "offline" and interactive_agent.online_enabled()
            and runner.adapter.configured and interactive_agent.reviewed_text_enabled()
            and inspect_online_input(body.question).allowed):
        try:
            query_embedding = query_embeddings.configured_encoder().encode(body.question.strip())
        except hybrid_retrieval.RetrievalUnavailable:
            query_embedding = None
    try:
        result = runner.run(
            body.question.strip(),
            mode=body.mode,
            top_k=body.top_k,
            run_id=run_id,
            query_embedding=query_embedding,
            text_release_id=body.text_release_id,
            read_context={key: value for key, value in ctx.items() if value},
        )
    except InvalidContext:
        audit_store.record_research(
            {
                "run_id": run_id,
                "mode": body.mode,
                "status": "refused",
                "degraded": False,
                "guard": {"category": "context", "reason": "invalid_context"},
            }
        )
        raise
    audit_store.record_research(result)
    if (
        result.get("status") == "refused"
        and result.get("guard", {}).get("category") == "availability"
        and result.get("guard", {}).get("reason") != "judge_unavailable"
    ):
        raise HTTPException(503, result.get("answer") or "研究服务暂时不可用")
    return result


@router.post("/api/feedback")
def feedback(body: FeedbackRequest, audit_store: AuditDep):
    if not inspect_input(body.message).allowed:
        raise HTTPException(422, "反馈内容超出研究范围")
    context = {key: value for key, value in body.read_context.items()
               if key in {"core_release_id", "evidence_release_id", "identity_release_id", "text_release_id"}}
    run_id = uuid.uuid4().hex
    state = {
        "run_id": run_id,
        "workflow": "research_feedback",
        "status": "submitted",
        "category": body.category,
        "message": body.message.strip(),
        "target_id": body.target_id,
        "source_run_id": body.run_id,
        "read_context": context,
        "created_at": time.time(),
    }
    audit_store.create_run(
        run_id=run_id,
        operation_key=f"feedback:{run_id}",
        workflow="research_feedback",
        state=state,
        release_id=context.get("core_release_id"),
        content_hash=None,
        event=("feedback_submitted", {"category": body.category, "target_id": body.target_id}),
    )
    return {"feedback_id": run_id, "status": "submitted"}


@router.get("/api/runs/{run_id}")
def get_run(run_id: str):
    result = agent.load_run(run_id)
    if result is None:
        raise HTTPException(404, "未找到工作流记录")
    return result
