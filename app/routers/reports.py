import asyncio
import csv
import io
import json
import time
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from starlette.concurrency import run_in_threadpool

from app import graph, hybrid_retrieval, report_draft
from app.access import OperatorDep, operator
from app.audit import AuditStore, AuditUnavailable
from app.dependencies import AuditDep, ReportDep, _audit_store, _ingestion_workflow
from app.postgres_events import PostgresListener
from app.settings import Settings, bounded_int
from app.workflows import ReportDraftMode, ReportTextMode, ResearchReportWorkflow, WorkflowConflict, WorkflowError

router = APIRouter()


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


class ReportApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reviewer: str = Field(min_length=1, max_length=120)
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    version: int | None = Field(default=None, ge=0, strict=True)


class ReportRejectionRequest(ReportApprovalRequest):
    reason: str = Field(min_length=1, max_length=500)


@router.post("/api/workflows/reports", dependencies=[Depends(operator)])
def start_report(report_workflow: ReportDep, body: ResearchWorkflowRequest):
    try:
        engine = Settings.from_env().report_engine
        if engine not in {"deterministic", "temporal"}:
            raise AuditUnavailable("Invalid ETHNOMED_REPORT_ENGINE configuration")
        if engine == "temporal":
            return asyncio.run(_start_temporal(report_workflow, body, Settings.from_env()))
        state = report_workflow.start(
            body.question,
            subjects=body.subjects,
            operation_key=body.operation_key,
            engine=engine,
            include_reviewed_text=body.include_reviewed_text,
            text_mode=body.text_mode,
            draft_mode=body.draft_mode,
        )
        if (
            state["status"] == "planning"
            and report_workflow.report_engine(state) == "deterministic"
            and not body.include_reviewed_text
        ):
            return report_workflow.advance(state["run_id"])
        return state
    except (graph.GraphUnavailable, hybrid_retrieval.RetrievalUnavailable, report_draft.DraftUnavailable) as exc:
        raise HTTPException(503, str(exc)) from exc
    except WorkflowConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except WorkflowError as exc:
        raise HTTPException(422, str(exc)) from exc


def _temporal_module():
    # Keep the offline API importable without the SDK and its native extensions.
    try:
        from app import temporal_reports
    except ImportError as exc:
        raise AuditUnavailable("Install the 'temporal' extra to run Temporal reports") from exc
    return temporal_reports


async def _start_temporal(report_workflow, body, settings):
    report_workflow.store.require_postgres()
    temporal = _temporal_module()
    client = await temporal.connect(settings)
    state = await run_in_threadpool(
        report_workflow.start, body.question, subjects=body.subjects, operation_key=body.operation_key,
        engine="temporal", include_reviewed_text=body.include_reviewed_text, text_mode=body.text_mode,
        draft_mode=body.draft_mode,
    )
    if report_workflow.report_engine(state) != "temporal" or state["status"] != "created":
        return await run_in_threadpool(report_status, report_workflow, state["run_id"])
    report_workflow._active_state(state)
    temporal_run_id = await temporal.start(client, settings, state)
    current = await run_in_threadpool(report_status, report_workflow, state["run_id"])
    return {**current, "temporal_run_id": current.get("temporal_run_id") or temporal_run_id}


def _submit_temporal(report, state, command):
    report._active_state(state)
    asyncio.run(_temporal_module().submit(Settings.from_env(), state, {**command, "version": state.version}))
    return report_status(report, state["run_id"])


def _review_decision(report, run_id, gate, identity, body, reason=None):
    state = report.get(run_id)
    reviewer = identity or body.reviewer.strip()
    if state and report.report_engine(state) == "temporal":
        if identity and body.reviewer.strip() != identity:
            raise WorkflowConflict("Reviewer does not match the authenticated operator")
        report._active_state(state)
        hash_key = "scope_hash" if gate == "scope" else "report_hash"
        if (not reviewer or body.version != state.version or state["status"] != f"waiting_{gate}_review"
                or body.content_hash != state.get(hash_key) or body.content_hash != report._review_hash(state, gate)):
            raise WorkflowConflict("Approval checkpoint or hash changed; reload the run")
        if reason is not None and not reason.strip():
            raise WorkflowError("invalid rejection reason")
        return _submit_temporal(report, state, {"kind": gate, "reviewer": reviewer,
                                                "content_hash": body.content_hash, "reason": reason})
    if reason is not None:
        return report.reject(run_id, gate=gate, reviewer=reviewer, content_hash=body.content_hash, reason=reason)
    method = report.approve_scope if gate == "scope" else report.approve_final
    return method(run_id, reviewer=reviewer, content_hash=body.content_hash)


@router.get("/api/workflows/reports/options")
def report_options(report_workflow: ReportDep):
    modes = report_workflow.reviewed_text_modes()
    return {
        "reviewed_text_enabled": bool(modes),
        "reviewed_text_modes": modes,
        "llm_draft_enabled": report_workflow.llm_draft_available(Settings.from_env().report_engine),
    }


@router.get("/api/workflows/reports", dependencies=[Depends(operator)])
def list_reports(
    audit_store: AuditDep,
    before: str | None = Query(default=None, pattern=r"^[0-9a-f]{32}$"),
    limit: int = Query(default=20, ge=1, le=100),
):
    try:
        return audit_store.list_reports(before=before, limit=limit)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/api/workflows/reports/{run_id}")
def report_status(report_workflow: ReportDep, run_id: str):
    state = report_workflow.get(run_id)
    if state is None:
        raise HTTPException(404, "未找到报告工作流")
    return {key: value for key, value in state.items() if key != "draft_payload"}


@router.post("/api/workflows/reports/{run_id}/resume", dependencies=[Depends(operator)])
def resume_report(report_workflow: ReportDep, run_id: str, body: WorkflowResumeRequest):
    try:
        state = report_workflow.get(run_id)
        if state and report_workflow.report_engine(state) == "temporal":
            if not body.clarification:
                return report_status(report_workflow, run_id)
            subjects = report_workflow._subjects(body.clarification)
            if state["status"] != "waiting_input" or not subjects:
                raise WorkflowConflict("Report is not accepting clarification")
            return _submit_temporal(report_workflow, state, {"kind": "clarify", "subjects": subjects})
        return report_workflow.request_resume(run_id, clarification=body.clarification or None)
    except (graph.GraphUnavailable, hybrid_retrieval.RetrievalUnavailable, report_draft.DraftUnavailable) as exc:
        raise HTTPException(503, str(exc)) from exc
    except WorkflowConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except WorkflowError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/api/workflows/reports/{run_id}/retry-draft", dependencies=[Depends(operator)])
def retry_report_draft(report_workflow: ReportDep, run_id: str):
    """Requeue a transient draft-provider failure under the existing scope approval."""
    try:
        state = report_workflow.get(run_id)
        if state and report_workflow.report_engine(state) == "temporal":
            raise WorkflowConflict("Temporal owns Activity retries. Start a new report after terminal failure.")
        return report_workflow.retry_draft(run_id)
    except WorkflowConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except WorkflowError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/api/workflows/reports/{run_id}/cancel", dependencies=[Depends(operator)])
def cancel_report(report_workflow: ReportDep, run_id: str):
    try:
        state = report_workflow.get(run_id)
        if state and report_workflow.report_engine(state) == "temporal":
            if state["status"] == "cancelled":
                return state
            if state["status"] in report_workflow.terminal:
                raise WorkflowConflict("Report cannot be cancelled in its current state")
            return _submit_temporal(report_workflow, state, {"kind": "cancel"})
        state = report_workflow.cancel(run_id)
    except WorkflowConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    if state is None:
        raise HTTPException(404, "未找到报告工作流")
    return state


@router.get("/api/workflows/reports/{run_id}/export")
def export_report(report_workflow: ReportDep, run_id: str, format: Literal["json", "markdown", "csv", "bibtex"] = "json"):
    state = report_workflow.get(run_id)
    if state is None:
        raise HTTPException(404, "未找到报告工作流")
    if state.get("status") != "completed" or not state.get("report"):
        raise HTTPException(409, "报告尚未完成，暂不能导出")
    evidence = {item.get("id"): item for item in state.get("evidence", []) if item.get("id")}
    report = state["report"]
    if format == "json":
        return JSONResponse({
            "run_id": run_id,
            "question": state.get("question"),
            "data_backend": state.get("data_backend"),
            "data_kind": state.get("data_kind"),
            "report": report,
            "evidence": [evidence[item] for item in report.get("citation_ids", []) if item in evidence],
            "scope_approval": state.get("scope_approval"),
            "final_approval": state.get("final_approval"),
        })
    if format == "markdown":
        lines = [f"# {report.get('title', '科研证据调研报告')}", "", f"**研究问题**：{state.get('question', '')}", "", "## 结论", ""]
        for claim in report.get("claims", []):
            refs = " ".join(f"[{report.get('citation_ids', []).index(identifier) + 1}]" for identifier in claim.get("citation_ids", []) if identifier in report.get("citation_ids", []))
            lines.append(f"- {claim.get('text', '')} {refs}".rstrip())
        lines.extend(["", "## 引用依据", ""])
        for index, identifier in enumerate(report.get("citation_ids", []), 1):
            item = evidence.get(identifier, {"id": identifier})
            lines.append(f"[{index}] {item.get('title') or identifier} · {item.get('source_locator') or item.get('source') or ''}")
        body, media = "\n".join(lines) + "\n", "text/markdown; charset=utf-8"
        suffix = "md"
    elif format == "csv":
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(("claim", "citation_id"))
        for claim in report.get("claims", []):
            for identifier in claim.get("citation_ids", []):
                writer.writerow((claim.get("text", ""), identifier))
        body, media, suffix = "\ufeff" + output.getvalue(), "text/csv; charset=utf-8", "csv"
    else:
        entries = []
        for index, identifier in enumerate(report.get("citation_ids", []), 1):
            item = evidence.get(identifier, {})
            title = str(item.get("title") or identifier).replace("{", "").replace("}", "")
            note = str(item.get("source_locator") or item.get("source") or "").replace("{", "").replace("}", "")
            entries.append(f"@misc{{ethnomed{index},\n  title = {{{title}}},\n  note = {{{note}}}\n}}")
        body, media, suffix = "\n\n".join(entries) + "\n", "application/x-bibtex; charset=utf-8", "bib"
    return Response(body, media_type=media, headers={"Content-Disposition": f'attachment; filename="ethnomed-report-{run_id}.{suffix}"'})


@router.post("/api/workflows/reports/{run_id}/scope-approval")
def approve_report_scope(report_workflow: ReportDep, reviewer: OperatorDep, run_id: str, body: ReportApprovalRequest):
    try:
        return _review_decision(report_workflow, run_id, "scope", reviewer, body)
    except WorkflowConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except WorkflowError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/api/workflows/reports/{run_id}/final-approval")
def approve_report_final(report_workflow: ReportDep, reviewer: OperatorDep, run_id: str, body: ReportApprovalRequest):
    try:
        return _review_decision(report_workflow, run_id, "final", reviewer, body)
    except WorkflowConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except WorkflowError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/api/workflows/reports/{run_id}/{gate}-rejection")
def reject_report(
    report_workflow: ReportDep,
    reviewer: OperatorDep,
    run_id: str,
    gate: Literal["scope", "final"],
    body: ReportRejectionRequest,
):
    try:
        return _review_decision(report_workflow, run_id, gate, reviewer, body, reason=body.reason)
    except WorkflowConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except WorkflowError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/api/workflows/{run_id}/events")
def workflow_events(
    request: Request, run_id: str, after: int = Query(default=0, ge=0), limit: int = Query(default=200, ge=1, le=1000)
):
    store, _ = _event_run(request, run_id)
    return {"events": store.replay_events(run_id, after=after, limit=limit)}


def _event_run(request: Request, run_id: str) -> tuple[AuditStore, dict]:
    audit_store = _audit_store(request)
    row = audit_store.get_run(run_id)
    if row:
        return audit_store, row
    ingestion_workflow = _ingestion_workflow(request)
    local_store = ingestion_workflow.store
    if local_store is not audit_store:
        row = local_store.get_run(run_id)
        if row and row["workflow"] == ingestion_workflow.name:
            return local_store, row
    raise HTTPException(404, "未找到工作流记录")


class ReportWakeups:
    def __init__(self, store: AuditStore):
        self._loop = asyncio.get_running_loop()
        self._events: dict[str, set[asyncio.Event]] = {}
        self._listener = PostgresListener(store.require_postgres(), self._received)

    def _received(self, run_id: str) -> None:
        if not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._wake, run_id)

    def _wake(self, run_id: str) -> None:
        groups = (self._events.get(run_id, set()),) if run_id else self._events.values()
        for group in groups:
            for event in group:
                event.set()

    def subscribe(self, run_id: str, event: asyncio.Event) -> None:
        self._events.setdefault(run_id, set()).add(event)

    def unsubscribe(self, run_id: str, event: asyncio.Event) -> None:
        entries = self._events[run_id]
        entries.remove(event)
        if not entries:
            del self._events[run_id]

    def close(self) -> None:
        self._listener.close()


_EVENT_BATCH = 200
_EVENT_POLL_SECONDS = 1
_EVENT_HEARTBEAT_SECONDS = 10
_EVENT_WINDOW_SECONDS = 30


@router.get("/api/workflows/{run_id}/events/stream")
def workflow_event_stream(
    request: Request,
    run_id: str,
    after: int = Query(default=0, ge=0, le=2**63 - 1),
    last_event_id: int | None = Header(default=None, ge=0, le=2**63 - 1),
    follow: bool = True,
):
    store, row = _event_run(request, run_id)
    follow = follow and row["workflow"] == ResearchReportWorkflow.name

    batch_size = bounded_int("ETHNOMED_SSE_REPLAY_LIMIT", _EVENT_BATCH, 1, 1000)

    async def stream(wake):
        cursor = max(after, last_event_id or 0)
        expires = time.monotonic() + _EVENT_WINDOW_SECONDS
        heartbeat = time.monotonic() + _EVENT_HEARTBEAT_SECONDS
        while True:
            if wake is not None:
                wake.clear()
            # A terminal status observed before replay guarantees its event is already committed.
            status = await run_in_threadpool(store.run_status, run_id) if follow else None
            events = await run_in_threadpool(store.replay_events, run_id, cursor, batch_size)
            for event in events:
                cursor = event["sequence"]
                yield f"id: {cursor}\nevent: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
            now = time.monotonic()
            if now >= expires:
                return
            if len(events) == batch_size:
                continue
            if not follow or status is None or status in ResearchReportWorkflow.terminal:
                return
            if events:
                heartbeat = now + _EVENT_HEARTBEAT_SECONDS
            elif now >= heartbeat:
                yield ": keep-alive\n\n"
                heartbeat = now + _EVENT_HEARTBEAT_SECONDS
            if wake is None:
                await asyncio.sleep(min(_EVENT_POLL_SECONDS, expires - now))
            else:
                delay = max(0.1, min(8, expires - now, heartbeat - now))
                try:
                    await asyncio.wait_for(wake.wait(), timeout=delay)
                except TimeoutError:
                    pass

    async def subscribed_stream():
        wakeups = getattr(request.app.state, "report_wakeups", None) if follow else None
        if wakeups is None or store.backend != "postgresql":
            async for item in stream(None):
                yield item
            return
        wake = asyncio.Event()
        wakeups.subscribe(run_id, wake)
        try:
            async for item in stream(wake):
                yield item
        finally:
            wakeups.unsubscribe(run_id, wake)

    return StreamingResponse(
        subscribed_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
