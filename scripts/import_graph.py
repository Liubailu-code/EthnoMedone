"""Import/audit a private core bundle; --publish switches the graph release atomically."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.logging_setup import configure_logging
from app import graph
from app.graph_bundle import load_manifest
from app.graph_import import audit, import_bundle

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--audit-only", action="store_true")
    parser.add_argument("--report", type=Path, default=Path("reports/graph-validation.json"))
    args = parser.parse_args()
    if args.audit_only and args.publish:
        parser.error("--audit-only cannot publish")
    try:
        result = audit(load_manifest(args.bundle)) if args.audit_only else import_bundle(args.bundle, publish=args.publish)
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result["passed"]:
            raise SystemExit(1)
    finally:
        graph.close()
