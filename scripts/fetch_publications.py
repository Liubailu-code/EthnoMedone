"""Collect an explicit PubMed query into ignored local staging."""
import argparse
import json
import os
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import ROOT
from app.publications import PublicationError, PubMed, collect


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query")
    parser.add_argument("--retmax", type=int, default=20, help="at most 5,000 matching PMIDs")
    parser.add_argument("--output", type=Path, default=ROOT / "data/ingest-staging/pubmed.json")
    args = parser.parse_args()
    private = (ROOT / "data/ingest-staging").resolve()
    output = args.output.resolve()
    if not output.is_relative_to(private) or not private.is_relative_to(ROOT / "data"):
        parser.error("output must be under data/ingest-staging")
    if not output.with_suffix(".checkpoint").resolve().is_relative_to(private):
        parser.error("checkpoint must stay under data/ingest-staging")
    try:
        with httpx.Client(timeout=30, follow_redirects=False) as client:
            print(json.dumps(collect(PubMed(client, os.getenv("NCBI_EMAIL", "")), args.query, args.retmax, output)))
    except (ValueError, OSError) as exc:
        parser.exit(1, f"{exc if isinstance(exc, PublicationError) else 'Unable to read or write the PubMed staging files'}\n")


if __name__ == "__main__":
    main()
