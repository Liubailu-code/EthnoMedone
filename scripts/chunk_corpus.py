"""Create ignored staging chunks from local JSON/Markdown source material.

No source file is copied to the repository and no Neo4j write is performed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.workflows import chunk_json_record, chunk_markdown


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path, help="a local source file or directory")
    parser.add_argument("--output", type=Path, default=Path("data/ingest-staging/chunks.jsonl"))
    args = parser.parse_args()
    root = args.source.expanduser().resolve()
    files = [root] if root.is_file() else sorted(p for p in root.rglob("*") if p.suffix.lower() in {".json", ".md", ".markdown", ".txt"})
    chunks = []
    for path in files:
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if path.suffix.lower() == ".json":
            payload = json.loads(raw.decode("utf-8"))
            records = payload if isinstance(payload, list) else [payload]
            chunks.extend(chunk for record in records if isinstance(record, dict)
                          for chunk in chunk_json_record(record, source_name=path.name, source_sha256=digest))
        else:
            chunks.extend(chunk_markdown(raw.decode("utf-8", errors="replace"), source_name=path.name, source_sha256=digest))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in chunks), encoding="utf-8")
    print(json.dumps({"files": len(files), "chunks": len(chunks), "output": str(args.output)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
