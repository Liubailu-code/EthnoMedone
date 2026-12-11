"""Poll PostgreSQL for runnable LangGraph reports in a separate process."""

import argparse
import logging
import signal
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from itertools import islice
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.logging_setup import configure_logging
from app import graph, observability
from app.audit import AuditStore
from app.model_adapter import close_shared_model_adapters
from app.postgres_events import PostgresListener
from app.report_worker import open_worker
from app.settings import Settings

logger = logging.getLogger("app.report_worker.cli")


def main() -> int:
    configure_logging()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Process one sweep and exit")
    parser.add_argument("--poll-seconds", type=float, default=10.0)
    parser.add_argument("--workers", type=int, default=4, help="Maximum reports processed concurrently")
    args = parser.parse_args()
    if not 0.25 <= args.poll_seconds <= 60:
        parser.error("--poll-seconds must be between 0.25 and 60")
    if not 1 <= args.workers <= 32:
        parser.error("--workers must be between 1 and 32")
    stopped = threading.Event()
    wake = threading.Event()

    def stop(_signum, _frame):
        stopped.set()
        wake.set()

    try:
        Settings.from_env().validate()
        with ExitStack() as stack:
            for signum in (signal.SIGINT, signal.SIGTERM):
                previous = signal.signal(signum, stop)
                stack.callback(signal.signal, signum, previous)
            stack.callback(observability.shutdown)
            stack.callback(graph.close)
            stack.callback(close_shared_model_adapters)
            store = AuditStore.from_env()
            stack.callback(store.close)
            worker = stack.enter_context(open_worker(store))
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=args.workers))
            if not args.once:
                listener = PostgresListener(store.require_postgres(), lambda _: wake.set())
                stack.callback(listener.close)
            while not stopped.is_set():
                wake.clear()
                failures = 0
                pending = worker.pending()
                while not stopped.is_set():
                    batch = list(islice(pending, args.workers))
                    if not batch:
                        break
                    futures = {}
                    for run_id in batch:
                        if stopped.is_set():
                            break
                        futures[pool.submit(worker.run, run_id)] = run_id
                    for future in as_completed(futures):
                        try:
                            future.result()
                        except Exception as exc:
                            failures += 1
                            logger.error("Report %s remains pending (%s)", futures[future], type(exc).__name__)
                if args.once:
                    return int(bool(failures))
                if not stopped.is_set():
                    wake.wait(args.poll_seconds)
            return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        logger.error("Report worker stopped (%s); check worker dependencies and PostgreSQL connectivity", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
