"""Isolated test worker blocked immediately after a committed Activity."""

import asyncio
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.report_worker import ReportActivities
from scripts.run_report_worker import run

execute = ReportActivities.execute


def block_after_commit(self, stage, args, *execution):
    result = execute(self, stage, args, *execution)
    if stage == "collect_graph_evidence":
        print("COLLECTION_COMMITTED", flush=True)
        threading.Event().wait()
    return result


ReportActivities.execute = block_after_commit
asyncio.run(run(2))
