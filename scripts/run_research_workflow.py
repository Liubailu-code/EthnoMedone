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
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--resume", metavar="RUN_ID")
    mode.add_argument("--operation-key", help="Use a new key to start a new report for a previously submitted question")
    parser.add_argument("--include-reviewed-text", action="store_true", help="Include locally retrieved approved excerpts in a new report")
    parser.add_argument("--text-mode", choices=("lexical", "hybrid", "hybrid-rerank"), default="lexical",
                        help="Hybrid modes send the question to the configured provider; rerank also sends approved excerpts")
    args = parser.parse_args()
    if args.resume and (args.include_reviewed_text or args.text_mode != "lexical"):
        parser.error("text options only apply to new reports")
    if args.text_mode != "lexical" and not args.include_reviewed_text:
        parser.error("hybrid modes require --include-reviewed-text")
    workflow = ResearchReportWorkflow()
    if args.resume:
        result = workflow.resume(args.resume, clarification=args.subjects or None)
    else:
        result = workflow.start(args.question, subjects=args.subjects, operation_key=args.operation_key,
                                include_reviewed_text=args.include_reviewed_text, text_mode=args.text_mode)
        if result["status"] == "planning":
            result = workflow.advance(result["run_id"])
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
