"""Explicit administrator commands for reviewed text index setup and import."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import graph
from app.text_indexes import ensure_indexes, import_embeddings, load_embeddings, prepare_fulltext


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("initialize", help="create both indexes and wait for ONLINE states")
    backfill = commands.add_parser("backfill-fulltext", help="tag a previously published release for indexing")
    backfill.add_argument("core_release_id")
    backfill.add_argument("text_release_id")
    embeddings = commands.add_parser("import-embeddings", help="import vectors from a local reviewed-release bundle")
    embeddings.add_argument("core_release_id")
    embeddings.add_argument("bundle", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "initialize":
            result = ensure_indexes()
        elif args.action == "backfill-fulltext":
            result = prepare_fulltext(args.core_release_id, args.text_release_id)
        else:
            result = import_embeddings(args.core_release_id, load_embeddings(args.bundle))
        print(json.dumps(result, indent=2))
    finally:
        graph.close()


if __name__ == "__main__":
    main()
