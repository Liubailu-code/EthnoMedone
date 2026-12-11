"""Temporal report Activities. All business I/O runs in Activities."""

import asyncio
from contextlib import nullcontext
from datetime import timedelta

from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker

from app import observability
from app.audit import AuditStore, report_position
from app.report_workflow import ResearchReportWorkflow
from app.temporal_workflow import TemporalResearchReport
from app.workflow_common import WorkflowConflict, WorkflowError


class ReportActivities:
    def __init__(self, store: AuditStore):
        self.store = store

    @property
    def handlers(self):
        return [
            self.initialize_report,
            self.resolve_entities,
            self.collect_graph_evidence,
            self.retrieve_reviewed_text,
            self.draft_report,
            self.validate_draft,
            self.finalize_report,
            self.apply_report_decision,
            self.append_audit_event,
        ]

    async def _run(self, args):
        info = activity.info()
        job = asyncio.create_task(
            asyncio.to_thread(
                self.execute,
                info.activity_type,
                args,
                info.workflow_id,
                info.workflow_run_id,
                info.attempt,
            )
        )
        try:
            while not job.done():
                activity.heartbeat()
                await asyncio.wait({job}, timeout=5)
            return await job
        except asyncio.CancelledError:
            job.cancel()
            raise
        except Exception as exc:
            raise ApplicationError(
                type(exc).__name__, type=type(exc).__name__, non_retryable=isinstance(exc, WorkflowError)
            ) from None

    def execute(self, stage, args, workflow_id, temporal_run_id, attempt=1):
        run_id, key = args["run_id"], args["operation_key"]
        payload = args.get("payload") or {}
        terminal_write = stage == "append_audit_event"
        report = ResearchReportWorkflow(self.store, engine="temporal", activity_operation=key)
        with observability.span("report.activity", "chain", run_id=run_id, engine="temporal", phase=stage) as note:
            scope = nullcontext(True) if terminal_write else self.store.report_worker_lock(run_id)
            with scope as acquired:
                if not acquired:
                    raise RuntimeError("Report activity already in progress")
                committed = self.store.report_operation(run_id, key)
                if committed is not None:
                    note(status="duplicate")
                    return committed
                state = report.get(run_id)
                if not state or state.get("workflow_id") != workflow_id:
                    raise WorkflowError("Unknown report")
                report._active_state(state)
                if state.get("temporal_run_id") not in {None, temporal_run_id}:
                    raise WorkflowConflict("Temporal run changed")
                if state["status"] in report.terminal or (not terminal_write and state.version != args["version"]):
                    return report_position(state, state.version)
                if attempt > 1:
                    self.store.append_event(
                        run_id,
                        "activity_retry",
                        {
                            "stage": stage,
                            "attempt": attempt,
                            "operation_key": key,
                            "version": state.version,
                            "workflow_id": workflow_id,
                            "temporal_run_id": temporal_run_id,
                            "read_context": state["read_context"],
                        },
                    )
                if stage == "initialize_report":
                    report._save(state, {**state, "temporal_run_id": temporal_run_id}, "planning")
                elif terminal_write:
                    after = {**state, "temporal_run_id": temporal_run_id}
                    if payload.get("kind") == "fail":
                        after["error"] = "activity_failed"
                    try:
                        report._save(state, after, "failed" if payload.get("kind") == "fail" else "cancelled")
                    except WorkflowConflict:
                        latest = report.get(run_id)
                        if latest and latest["status"] in report.terminal:
                            return report_position(latest, latest.version)
                        raise RuntimeError("Report checkpoint advanced during terminal transition") from None
                elif stage == "apply_report_decision":
                    if payload["kind"] == "clarify":
                        report.request_resume(run_id, clarification=payload["subjects"])
                    else:
                        report._decide(
                            run_id,
                            payload["kind"],
                            reviewer=payload["reviewer"],
                            content_hash=payload["content_hash"],
                            reason=payload.get("reason"),
                        )
                else:
                    report._advance(run_id)
                committed = self.store.report_operation(run_id, key)
                if committed is None:
                    raise RuntimeError("Activity did not commit a report transition")
                note(status=committed["status"])
                return committed

    @activity.defn
    async def initialize_report(self, args: dict) -> dict:
        return await self._run(args)

    @activity.defn
    async def resolve_entities(self, args: dict) -> dict:
        return await self._run(args)

    @activity.defn
    async def collect_graph_evidence(self, args: dict) -> dict:
        return await self._run(args)

    @activity.defn
    async def retrieve_reviewed_text(self, args: dict) -> dict:
        return await self._run(args)

    @activity.defn
    async def draft_report(self, args: dict) -> dict:
        return await self._run(args)

    @activity.defn
    async def validate_draft(self, args: dict) -> dict:
        return await self._run(args)

    @activity.defn
    async def finalize_report(self, args: dict) -> dict:
        return await self._run(args)

    @activity.defn
    async def apply_report_decision(self, args: dict) -> dict:
        return await self._run(args)

    @activity.defn
    async def append_audit_event(self, args: dict) -> dict:
        return await self._run(args)


def create_worker(client, store, queue, *, concurrency=4):
    store.require_postgres()
    return Worker(
        client,
        task_queue=queue,
        activities=ReportActivities(store).handlers,
        workflows=[TemporalResearchReport],
        max_concurrent_activities=concurrency + 1,
        graceful_shutdown_timeout=timedelta(seconds=15),
    )
