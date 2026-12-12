from typing import Annotated

from fastapi import Depends, HTTPException, Query, Request

from app.audit import AuditStore
from app.workflows import IngestionWorkflow, ResearchReportWorkflow


def _audit_store(request: Request) -> AuditStore:
    return request.app.state.audit_store


def _report_workflow(request: Request) -> ResearchReportWorkflow:
    return request.app.state.report_workflow


def _ingestion_workflow(request: Request) -> IngestionWorkflow:
    return request.app.state.ingestion_workflow


AuditDep = Annotated[AuditStore, Depends(_audit_store)]
ReportDep = Annotated[ResearchReportWorkflow, Depends(_report_workflow)]
IngestionDep = Annotated[IngestionWorkflow, Depends(_ingestion_workflow)]


def read_versions(
    core_release_id: str | None = Query(default=None, max_length=120),
    evidence_release_id: str | None = Query(default=None, max_length=120),
    identity_release_id: str | None = Query(default=None, max_length=120),
):
    return dict(
        core_release_id=core_release_id,
        evidence_release_id=evidence_release_id,
        identity_release_id=identity_release_id,
    )


def pagination_context(after, ctx):
    if after and (not ctx.get("core_release_id") or not ctx.get("evidence_release_id")):
        raise HTTPException(422, "续页必须携带首次响应的核心与证据版本。")
    return ctx
