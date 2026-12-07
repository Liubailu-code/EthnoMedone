"""LangGraph report orchestration. The audit ledger owns all report content and decisions."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TypedDict

from app.audit import AuditStore, AuditUnavailable
from app.workflows import ResearchReportWorkflow


class ReportPosition(TypedDict):
    run_id: str
    status: str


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
                current = self.workflow.advance(run_id)
            return {"status": current["status"] if current else "missing"}

        def route(position: ReportPosition):
            if position["status"] in self.workflow.runnable:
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
        from langgraph.types import Command

        with self.store.report_worker_lock(run_id) as acquired:
            if not acquired:
                return False
            current = self.workflow.get(run_id)
            if (not current or self.workflow.report_engine(current) != "langgraph"
                    or current["status"] not in self.workflow.runnable):
                return False
            config = {"configurable": {"thread_id": f"research-report:{run_id}"}, "recursion_limit": 16}
            snapshot = self.graph.get_state(config)
            if any(task.interrupts for task in snapshot.tasks):
                resume = Command(resume=True)
            elif snapshot.next:
                resume = None
            else:
                resume = {"run_id": run_id, "status": current["status"]}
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

    with ConnectionPool(store.require_postgres(), min_size=1, max_size=2, timeout=5, open=False,
                        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}) as pool:
        saver = PostgresSaver(pool)
        with store.report_worker_lock():
            saver.setup()
        yield ReportWorker(store, saver)
