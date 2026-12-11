"""Run the optional Temporal report worker."""

import argparse
import asyncio
import logging
import signal
import sys
from contextlib import ExitStack
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import graph, observability
from app.audit import AuditStore
from app.logging_setup import configure_logging
from app.model_adapter import close_shared_model_adapters
from app.settings import Settings, bounded_int


async def run(workers):
    from app.report_worker import create_worker
    from app.temporal_reports import connect

    settings = Settings.from_env()
    settings.validate()
    if settings.report_engine != "temporal":
        raise ValueError("ETHNOMED_REPORT_ENGINE must be temporal")
    with ExitStack() as cleanup:
        cleanup.callback(observability.shutdown)
        cleanup.callback(graph.close)
        cleanup.callback(close_shared_model_adapters)
        store = AuditStore.from_env(pool_size=bounded_int("ETHNOMED_REPORT_WORKER_POOL", 8, 2, 32))
        cleanup.callback(store.close)
        store.require_postgres()
        client = await connect(settings)
        worker = create_worker(client, store, settings.temporal_task_queue, concurrency=workers)
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signum, lambda: asyncio.create_task(worker.shutdown()))
            cleanup.callback(loop.remove_signal_handler, signum)
        await worker.run()


def main() -> int:
    configure_logging()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    if not 1 <= args.workers <= 32:
        parser.error("--workers must be between 1 and 32")
    try:
        asyncio.run(run(args.workers))
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        logging.getLogger(__name__).error("Temporal report worker stopped (%s)", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
