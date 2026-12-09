"""Poll PostgreSQL for runnable LangGraph reports in a separate process."""

import argparse
import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.audit import AuditStore
from app.report_worker import open_worker


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Process one sweep and exit")
    parser.add_argument("--poll-seconds", type=float, default=2.0)
    parser.add_argument("--workers", type=int, default=4, help="Maximum reports processed concurrently")
    args = parser.parse_args()
    if not 0.25 <= args.poll_seconds <= 60:
        parser.error("--poll-seconds must be between 0.25 and 60")
    if not 1 <= args.workers <= 32:
        parser.error("--workers must be between 1 and 32")
    try:
        with open_worker(AuditStore.from_env()) as worker:
            while True:
                failures = 0
                run_ids = list(worker.pending())
                with ThreadPoolExecutor(max_workers=args.workers) as pool:
                    futures = {pool.submit(worker.run, run_id): run_id for run_id in run_ids}
                    for future in as_completed(futures):
                        run_id = futures[future]
                        try:
                            future.result()
                        except Exception as exc:
                            failures += 1
                            logging.error("Report %s remains pending (%s)", run_id, type(exc).__name__)
                if args.once:
                    return int(bool(failures))
                time.sleep(args.poll_seconds)
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        logging.error("Report worker stopped (%s); check worker dependencies and PostgreSQL connectivity", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
