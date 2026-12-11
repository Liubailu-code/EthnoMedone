"""Import/audit source evidence; only --publish makes it visible to graph queries."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.logging_setup import configure_logging
from app import graph
from app.evidence_import import import_bundle

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--audit-only", action="store_true")
    parser.add_argument("--report", type=Path, default=Path("reports/evidence-validation.json"))
    args = parser.parse_args()
    if args.audit_only and args.publish:
        parser.error("An audit cannot publish")
    try:
        report = import_bundle(args.bundle, publish=args.publish, audit_only=args.audit_only)
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if not report["passed"]:
            raise SystemExit(1)
    finally:
        graph.close()
