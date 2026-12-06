"""CLI for starting/resuming the deterministic report workflow."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.workflows import ResearchReportWorkflow


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("question")
    parser.add_argument("subjects", nargs="*")
    parser.add_argument("--resume", metavar="RUN_ID")
    args = parser.parse_args()
    workflow = ResearchReportWorkflow()
    if args.resume:
        result = workflow.resume(args.resume, clarification=args.subjects or None)
    else:
        result = workflow.start(args.question, subjects=args.subjects)
        result = workflow.advance(result["run_id"], clarification=args.subjects or None)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
