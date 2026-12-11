"""LangGraph report orchestration. The audit ledger owns all report content and decisions."""

from collections.abc import Iterator
from contextlib import contextmanager
import time
from typing import NotRequired, TypedDict

from app import observability
from app.audit import AuditStore, AuditUnavailable
from app.settings import bounded_int
from app.workflows import ResearchReportWorkflow, WorkflowConflict


class ReportPosition(TypedDict):
    run_id: str
    status: str
    next_retry_at: NotRequired[float]


class ReportWorker:
    def __init__(self, store: AuditStore, checkpointer):
        from langgraph.graph import END, START, StateGraph
        from langgraph.types import interrupt

        self.store = store
        self.workflow = ResearchReportWorkflow(store, engine="langgraph")

        def advance(position: ReportPosition):
            run_id = position["run_id"]
            current = self.workflow.get(run_id)
            if current and current["status"] in self.workflow.runnable:
                try:
                    current = self.workflow.advance(run_id)
                except WorkflowConflict:
                    current = self.workflow.get(run_id)
                    if not current or current["status"] != "cancelled":
                        raise
            result = {"status": current["status"] if current else "missing"}
            next_retry_at = getattr(current, "next_retry_at", None) if current else None
            if next_retry_at is not None:
                result["next_retry_at"] = next_retry_at
            return result

        def route(position: ReportPosition):
            if position["status"] in self.workflow.runnable:
                if position.get("next_retry_at") and position["next_retry_at"] > time.time():
                    return "await_human"
                return "advance"
            if position["status"] in self.workflow.waiting:
                return "await_human"
            return END

        def await_human(position: ReportPosition):
            # A resume command is only a wake-up; the audited decision is read by advance.
            interrupt({"status": position["status"]})
            return {}

        graph = StateGraph(ReportPosition)
        graph.add_node("advance", advance)
        graph.add_node("await_human", await_human)
        graph.add_edge(START, "advance")
        graph.add_conditional_edges("advance", route, ["advance", "await_human", END])
        graph.add_edge("await_human", "advance")
        self.graph = graph.compile(checkpointer=checkpointer)

    def run(self, run_id: str) -> bool:
        with observability.span("report.worker", "chain", run_id=run_id, engine="langgraph") as note:
            ran = self._run(run_id)
            note(status="processed" if ran else "skipped")
            return ran

    def _run(self, run_id: str) -> bool:
        from langgraph.types import Command

        with self.store.report_worker_lock(run_id) as acquired:
            if not acquired:
                return False
            current = self.workflow.get(run_id)
            if (not current or self.workflow.report_engine(current) != "langgraph"
                    or current["status"] not in self.workflow.runnable):
                return False
            config = {"configurable": {"thread_id": f"research-report:{run_id}"}, "recursion_limit": 32}
            snapshot = self.graph.get_state(config)
            if any(task.interrupts for task in snapshot.tasks):
                resume = Command(resume=True)
            elif snapshot.next:
                resume = None
            else:
                resume = {"run_id": run_id, "status": current["status"]}
                next_retry_at = getattr(current, "next_retry_at", None)
                if next_retry_at is not None:
                    resume["next_retry_at"] = next_retry_at
            self.graph.invoke(resume, config, durability="sync")
            return True

    def pending(self) -> Iterator[str]:
        after = ""
        while batch := self.store.runnable_reports(after=after):
            yield from batch
            after = batch[-1]


@contextmanager
def open_worker(store: AuditStore) -> Iterator[ReportWorker]:
    try:
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool
        from langgraph.checkpoint.postgres import PostgresSaver
    except ImportError:
        raise AuditUnavailable("Install the 'worker' extra to run LangGraph reports") from None

    pool_size = bounded_int("ETHNOMED_REPORT_WORKER_POOL", 8, 2, 32)
    with ConnectionPool(store.require_postgres(), min_size=1, max_size=pool_size, timeout=5, open=False,
                        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}) as pool:
        saver = PostgresSaver(pool)
        # Schema setup is a short transaction. Worker execution uses the
        # session-level per-run lock below and never holds a lock across RPCs.
        with store._transaction(write=True) as db:
            db.execute("SELECT pg_advisory_xact_lock(482906321722)")
            saver.setup()
        yield ReportWorker(store, saver)
