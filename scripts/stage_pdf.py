"""Stage a local PDF under data/ingest-staging/pdf; never writes Neo4j."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import ROOT
from app.docling_ingest import stage_pdf


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--source-key", required=True)
    parser.add_argument("--artifacts", type=Path, help="Use layout/table parsing with local Docling model assets")
    args = parser.parse_args()
    staging = ROOT / "data/ingest-staging"
    output = (staging / "pdf").resolve()
    if not output.is_relative_to(staging) or not staging.resolve().is_relative_to(ROOT / "data"):
        parser.error("PDF staging directory must stay under local data/ingest-staging")
    try:
        result = stage_pdf(args.pdf, output, namespace=args.namespace, source_key=args.source_key, artifacts=args.artifacts)
    except (ValueError, OSError, KeyError) as exc:
        parser.exit(1, f"PDF staging failed: {exc if isinstance(exc, ValueError) else 'invalid local staging files'}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
