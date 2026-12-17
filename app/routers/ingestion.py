from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app.access import OperatorDep, operator
from app.audit import AuditConflict
from app.corpus import SOURCE_SUFFIXES
from app.text_release import CorpusReview
from app.dependencies import AuditDep, IngestionDep
from app.relation_review import RelationReviewStore, ReviewDecision
from app.settings import env_text
from app.workflows import WorkflowConflict, WorkflowError

router = APIRouter()


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reviewer: str = Field(min_length=1, max_length=120)
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    version: int = Field(strict=True, ge=0)
    reason: str | None = Field(default=None, min_length=1, max_length=500)


class IngestionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_path: str = Field(min_length=1, max_length=500)
    operation_key: str | None = Field(default=None, max_length=200)


class TextPublicationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review: CorpusReview
    expected_current: str | None = Field(default=None, max_length=120)


def _ingestion_root() -> Path:
    configured = env_text("ETHNOMED_INGEST_ROOT")
    if not configured:
        raise HTTPException(404, "Local corpus staging is disabled")
    return Path(configured).expanduser().resolve()


def _ingestion_summary(state: dict) -> dict:
    chunks = state.get("chunks", [])
    return {
        "run_id": state["run_id"],
        "status": state["status"],
        "version": state["version"],
        "chunk_count": len(chunks),
        "restricted_chunk_count": sum(chunk.get("safety_class") == "clinical_restricted" for chunk in chunks),
        "content_hash": state.get("content_hash"),
    }


@router.post("/api/workflows/ingest/stage", dependencies=[Depends(operator)])
def stage_ingestion(ingestion_workflow: IngestionDep, body: IngestionRequest):
    root = _ingestion_root()
    source = Path(body.source_path)
    if source.anchor:
        raise HTTPException(422, "Use a path relative to the configured corpus directory")
    try:
        path = (root / source).resolve(strict=True)
        if (
            not path.is_relative_to(root)
            or path.suffix.lower() not in SOURCE_SUFFIXES
            or not path.is_file()
            or path.stat().st_size > 16 * 1024 * 1024
        ):
            raise HTTPException(422, "Source must be a supported local corpus file of at most 16 MiB")
    except (OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(422, "Unable to open the local corpus source") from exc
    try:
        return _ingestion_summary(ingestion_workflow.stage(path, operation_key=body.operation_key))
    except (WorkflowError, OSError) as exc:
        raise HTTPException(422, "Unable to stage the local corpus source") from exc


@router.post("/api/workflows/ingest/{run_id}/approval")
def approve_ingestion(ingestion_workflow: IngestionDep, reviewer: OperatorDep, run_id: str, body: ApprovalRequest):
    _ingestion_root()
    try:
        review = {"reviewer": reviewer or body.reviewer, "content_hash": body.content_hash, "version": body.version}
        if body.reason is not None:
            return _ingestion_summary(ingestion_workflow.reject(run_id, **review, reason=body.reason))
        return _ingestion_summary(ingestion_workflow.approve(run_id, **review))
    except WorkflowConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except WorkflowError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/api/workflows/ingest/{run_id}/publish-text", dependencies=[Depends(operator)])
def publish_ingestion_text(ingestion_workflow: IngestionDep, run_id: str, body: TextPublicationRequest):
    _ingestion_root()
    try:
        return _ingestion_summary(ingestion_workflow.publish_text(
            run_id, body.review, expected_current=body.expected_current
        ))
    except WorkflowError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/api/relation-review/{namespace}", dependencies=[Depends(operator)])
def relation_queue(
    namespace: str,
    audit: AuditDep,
    status: str = "pending",
    after: str | None = None,
    limit: int = Query(default=25, ge=1, le=100),
):
    try:
        return RelationReviewStore(audit).list(namespace, status=status, after=after, limit=limit)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/api/relation-review/{namespace}/{candidate_id}", dependencies=[Depends(operator)])
def relation_candidate(namespace: str, candidate_id: str, audit: AuditDep):
    try:
        return RelationReviewStore(audit).inspect(namespace, candidate_id)
    except AuditConflict as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/api/relation-review/{namespace}/{candidate_id}")
def decide_relation(namespace: str, candidate_id: str, body: ReviewDecision, audit: AuditDep, reviewer: OperatorDep):
    try:
        if reviewer:
            body = ReviewDecision.model_validate({**body.model_dump(), "reviewer": reviewer})
        return RelationReviewStore(audit).decide(namespace, candidate_id, body)
    except AuditConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
