"""Export the configured source core without modifying the source database."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.graph_bundle import DEFAULT_SOURCE, build_bundle

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = build_bundle(args.source, args.output)
    print(json.dumps(report, ensure_ascii=False, indent=2))
