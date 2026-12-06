"""Rate-limited, resumable public abstract fetcher (PubMed E-utilities).

The output is a local ignored staging file.  It stores metadata/abstracts only
when the caller explicitly supplies a query and never changes the graph.
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.parse
import urllib.request
from pathlib import Path


def request_json(url: str, *, timeout: float = 30.0):
    request = urllib.request.Request(url, headers={"User-Agent": "EthnoMedOne/0.1 research-ingest"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("query")
    parser.add_argument("--retmax", type=int, default=20)
    parser.add_argument("--output", type=Path, default=Path("data/ingest-staging/pubmed.jsonl"))
    parser.add_argument("--min-interval", type=float, default=0.34)
    args = parser.parse_args()
    retmax = max(1, min(args.retmax, 5000))
    base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
    encoded = urllib.parse.urlencode({"db": "pubmed", "term": args.query, "retmode": "json", "retmax": retmax})
    ids = request_json(base + "esearch.fcgi?" + encoded).get("esearchresult", {}).get("idlist", [])
    time.sleep(max(0.0, args.min_interval))
    if not ids:
        records = []
    else:
        fetch = urllib.parse.urlencode({"db": "pubmed", "id": ",".join(ids), "retmode": "json"})
        payload = request_json(base + "esummary.fcgi?" + fetch)
        records = [dict(payload.get("result", {}).get(item, {}), pmid=item) for item in ids]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(json.dumps({"query": args.query, "records": len(records), "output": str(args.output)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
