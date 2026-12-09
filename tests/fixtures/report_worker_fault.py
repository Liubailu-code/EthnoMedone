"""Subprocess fixture: pause at an exact report boundary until pytest kills us."""

import argparse
import sys
from pathlib import Path
from threading import Event

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.audit import AuditStore
from scripts import run_report_worker


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    parser.add_argument("boundary", choices=("scope_transaction", "draft_transaction", "completion_committed"))
    args = parser.parse_args()

    def pause():
        print(f"FAULT_READY:{args.boundary}", flush=True)
        Event().wait(90)
        raise RuntimeError("parent did not terminate worker")

    append_event = AuditStore._append_event
    transition = AuditStore.transition_report

    def pause_in_transaction(store, db, run_id, event_type, payload):
        event = append_event(store, db, run_id, event_type, payload)
        target = "waiting_scope_review" if args.boundary == "scope_transaction" else "waiting_final_review"
        if run_id == args.run_id and event_type == "state_changed" and payload["status"] == target:
            pause()
        return event

    def pause_after_commit(store, before, after, **options):
        transition(store, before, after, **options)
        if before["run_id"] == args.run_id and after["status"] == "completed":
            pause()

    if args.boundary == "completion_committed":
        AuditStore.transition_report = pause_after_commit
    else:
        AuditStore._append_event = pause_in_transaction
    sys.argv[1:] = ["--once"]
    return run_report_worker.main()


if __name__ == "__main__":
    raise SystemExit(main())
