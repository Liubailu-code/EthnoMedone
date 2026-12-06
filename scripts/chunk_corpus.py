"""Build or verify a local staging bundle; never publishes to Neo4j."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import ROOT
from app.corpus_bundle import build_bundle, verify_bundle


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="source file or directory, or an existing bundle with --verify")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    private = (ROOT / "data/ingest-staging").resolve()
    if args.verify:
        if args.output is not None:
            parser.error("--verify does not accept --output")
        manifest = verify_bundle(args.source)
    else:
        output = (args.output or private / "corpus-v1").resolve()
        if not output.is_relative_to(private) or not private.is_relative_to(ROOT / "data"):
            parser.error("output must be under data/ingest-staging")
        manifest = build_bundle(args.source, output)
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
