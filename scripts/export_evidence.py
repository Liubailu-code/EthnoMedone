"""Export provenance from the configured read-only source into a private evidence bundle."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.evidence_bundle import build
from app.graph_bundle import DEFAULT_SOURCE

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, default=Path("data/private/core-graph-v1"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(build(args.core, DEFAULT_SOURCE, DEFAULT_SOURCE.with_name("relation_sources.sqlite"), args.output), ensure_ascii=False, indent=2))
