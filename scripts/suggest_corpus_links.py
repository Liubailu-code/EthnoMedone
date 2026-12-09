"""Write local, unreviewed link candidates using a published Neo4j identity release."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import graph
from app.config import ROOT
from app.corpus import encode
from app.corpus_linking import suggest_bundle


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--core-release-id")
    parser.add_argument("--identity-release-id")
    args = parser.parse_args()
    staging = (ROOT / "data/ingest-staging").resolve()
    output = args.output.resolve()
    if not output.is_relative_to(staging) or not staging.is_relative_to(ROOT / "data"):
        parser.error("output must be under data/ingest-staging")
    if output.is_relative_to(args.bundle.resolve()):
        parser.error("output must be separate from the immutable staging bundle")
    context = {"core_release_id": args.core_release_id, "identity_release_id": args.identity_release_id}
    try:
        result = suggest_bundle(args.bundle, context=context)
        with output.open("xb") as stream:
            stream.write(encode(result) + b"\n")
        print(json.dumps({key: value for key, value in result.items() if key != "suggestions"}, indent=2))
    finally:
        graph.close()


if __name__ == "__main__":
    main()
