"""Submit and review local PDF relation candidates in PostgreSQL, without publishing."""

import argparse
import json
import re
import sys
from pathlib import Path

from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.audit import AuditConflict, AuditUnavailable
from app.config import ROOT
from app.corpus_bundle import FILES
from app.relation_review import CandidateBatch, QUEUE_STATUSES, RelationReviewStore, ReviewDecision

_MAX_BATCH_BYTES = 256 * 1024


def _bundle_path(directory: str) -> Path:
    if not re.fullmatch(r"pdf-[0-9a-f]{32}", directory):
        raise ValueError("provide a staging directory ID returned by stage_pdf.py")
    folder = ROOT / "data/ingest-staging/pdf" / directory
    if folder.resolve(strict=True) != folder or not folder.is_dir():
        raise ValueError("PDF staging bundle must be a real local directory")
    for name in ("manifest.json", *(f"{key}.jsonl" for key in FILES)):
        path = folder / name
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError("PDF staging bundle must contain only local evidence files")
    return folder


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    submit = commands.add_parser("submit", help="Submit a reviewed-by-operator proposal file to the pending queue")
    submit.add_argument("directory", help="Directory ID returned by stage_pdf.py")
    submit.add_argument("batch", type=Path, help="Local JSON file of proposed relations")
    queue = commands.add_parser("list", help="List candidates in a source namespace")
    queue.add_argument("namespace")
    queue.add_argument("--status", choices=QUEUE_STATUSES, default="pending")
    queue.add_argument("--after")
    queue.add_argument("--limit", type=int, default=25)
    inspect = commands.add_parser("inspect", help="Show a candidate and its review history")
    decide = commands.add_parser("decide", help="Record a decision using the current hash and revision")
    for command in (inspect, decide):
        command.add_argument("namespace")
        command.add_argument("candidate_id")
    decide.add_argument("decision", choices=("accept", "reject", "withdraw"))
    decide.add_argument("--candidate-sha256", required=True)
    decide.add_argument("--revision", required=True, type=int)
    decide.add_argument("--reviewer", required=True)
    decide.add_argument("--reason", required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "submit":
            folder = _bundle_path(args.directory)
            with args.batch.open("rb") as stream:
                raw = stream.read(_MAX_BATCH_BYTES + 1)
            if len(raw) > _MAX_BATCH_BYTES:
                raise ValueError("candidate batch exceeds the file size budget")
            result = RelationReviewStore.from_env().submit(folder, CandidateBatch.model_validate_json(raw))
        elif args.command == "list":
            result = RelationReviewStore.from_env().list(args.namespace, status=args.status,
                                                        after=args.after, limit=args.limit)
        elif args.command == "inspect":
            result = RelationReviewStore.from_env().inspect(args.namespace, args.candidate_id)
        else:
            review = ReviewDecision(decision=args.decision, candidate_sha256=args.candidate_sha256,
                                    revision=args.revision, reviewer=args.reviewer, reason=args.reason)
            result = RelationReviewStore.from_env().decide(args.namespace, args.candidate_id, review)
    except ValidationError:
        parser.exit(2, "Invalid candidate batch or review decision. Check the input format and limits.\n")
    except (OSError, KeyError, TypeError, json.JSONDecodeError):
        parser.exit(1, "Unable to read valid local staging files.\n")
    except (ValueError, AuditConflict, AuditUnavailable) as exc:
        parser.exit(1, f"Relation review failed: {exc}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
