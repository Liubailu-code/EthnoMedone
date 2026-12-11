"""Deterministic Temporal orchestration for report contract v1."""

import asyncio
import hashlib
import json
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

WORKFLOW_NAME = "EthnoMedResearchReportV1"
TERMINAL = frozenset({"completed", "rejected", "failed", "cancelled"})
WAITING = {"waiting_input": "clarify", "waiting_scope_review": "scope", "waiting_final_review": "final"}
NEXT = {
    "created": "initialize_report",
    "planning": "resolve_entities",
    "clarification_pending": "resolve_entities",
    "approved_scope": "draft_report",
    "drafting_validation": "validate_draft",
    "approved_final": "finalize_report",
}
PHASES = {
    "planning": "resolving",
    "clarification_pending": "resolving",
    "gathering": "collected",
    "waiting_scope_review": "scope_pending",
    "approved_scope": "drafting",
    "drafting_validation": "drafting",
    "waiting_final_review": "final_pending",
    "approved_final": "final_pending",
}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@workflow.defn(name=WORKFLOW_NAME)
class TemporalResearchReport:
    def __init__(self):
        self.position = {"status": "created", "version": 0}
        self.decision = None
        self.cancelled = False
        self.run_id = ""

    @workflow.run
    async def run(self, request: dict) -> str:
        self.run_id = request["run_id"]
        self.position.update(read_context=request["read_context"], text_release_id=request.get("text_release_id"))
        while self.position["status"] not in TERMINAL:
            status = self.position["status"]
            if self.cancelled:
                await self._stage("append_audit_event", {"kind": "cancel"}, interruptible=False)
                continue
            try:
                if status in WAITING:
                    await workflow.wait_condition(lambda: self.decision is not None or self.cancelled)
                    if self.cancelled:
                        continue
                    await self._stage("apply_report_decision", self.decision)
                    self.decision = None
                else:
                    if status == "gathering":
                        stage = (
                            "retrieve_reviewed_text"
                            if self.position.get("graph_evidence_collected")
                            else "collect_graph_evidence"
                        )
                    else:
                        stage = NEXT[status]
                    await self._stage(stage)
            except ActivityError:
                if not self.cancelled:
                    await self._stage("append_audit_event", {"kind": "fail"}, interruptible=False)
        return self.position["status"]

    async def _stage(self, stage, payload=None, *, interruptible=True):
        position = self.position
        operation_key = ":".join(
            (
                self.run_id,
                stage,
                digest([position["version"], payload]),
                digest([position.get("read_context"), position.get("text_release_id")]),
            )
        )
        task = workflow.start_activity(
            stage,
            {"run_id": self.run_id, "version": position["version"], "operation_key": operation_key, "payload": payload},
            start_to_close_timeout=timedelta(minutes=2),
            heartbeat_timeout=timedelta(seconds=20),
            schedule_to_close_timeout=timedelta(minutes=8),
            retry_policy=RetryPolicy(maximum_attempts=4, maximum_interval=timedelta(seconds=10)),
        )
        if interruptible:
            await workflow.wait_condition(lambda: task.done() or self.cancelled)
            if self.cancelled and not task.done():
                task.cancel()
                # Consume the cancellation delivered by Temporal.
                try:
                    await task
                except (asyncio.CancelledError, ActivityError):
                    pass
                return
        self.position = await task

    @workflow.query
    def report_position(self) -> dict:
        status = self.position["status"]
        return {**self.position, "phase": PHASES.get(status, status), "cancel_requested": self.cancelled}

    def _can_accept(self, command):
        kind = command.get("kind")
        status = self.position["status"]
        if status in TERMINAL or self.cancelled:
            return False
        if kind == "cancel":
            return True
        if (
            self.decision is not None
            or self.position["version"] != command.get("version")
            or WAITING.get(status) != kind
        ):
            return False
        if kind == "scope":
            return self.position["scope_hash"] == command.get("content_hash")
        if kind == "final":
            return self.position["report_hash"] == command.get("content_hash")
        return kind == "clarify"

    def _accept(self, command):
        if self._can_accept(command):
            if command["kind"] == "cancel":
                self.cancelled = True
            else:
                self.decision = command
            return True
        return False

    @workflow.signal
    def submit_scope_decision(self, command: dict):
        self._accept({**command, "kind": "scope"})

    @workflow.signal
    def submit_final_decision(self, command: dict):
        self._accept({**command, "kind": "final"})

    @workflow.signal
    def submit_clarification(self, command: dict):
        self._accept({**command, "kind": "clarify"})

    @workflow.signal
    def cancel_report(self):
        self._accept({"kind": "cancel"})

    @workflow.update
    def submit_command(self, command: dict) -> bool:
        # The HTTP caller needs a synchronous conflict result. Signals share
        # the same validation and transition path for asynchronous clients.
        if not self._accept(command):
            raise ApplicationError("Report checkpoint changed", type="ReportConflict", non_retryable=True)
        return True
