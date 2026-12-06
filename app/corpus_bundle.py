"""Immutable staging bundles. This module never connects to Neo4j."""

import hashlib
import json
from collections import Counter
from contextlib import ExitStack
from pathlib import Path

from app.corpus import REVIEW_STATUS, SOURCE_SUFFIXES, VERSION, encode, extract, portable_source, sha256, stable_id
from app.graph_bundle import file_hash

FILES = ("documents", "chunks", "restricted_chunks")
FORMAT = "ethnomedone-local-corpus-staging-v1"


def build_bundle(source: Path, output: Path) -> dict:
    source = source.resolve(strict=True)
    output = output.resolve()
    if output == source or (source.is_dir() and output.is_relative_to(source)):
        raise ValueError("bundle output must be separate from the source")
    files = ([source] if source.is_file() else
             sorted(p for p in source.rglob("*") if p.is_file() and p.suffix.lower() in SOURCE_SUFFIXES))
    if not files:
        raise ValueError("no supported corpus files")
    output.mkdir(parents=True, exist_ok=False)
    counts = Counter()
    empty_sources = 0
    with ExitStack() as stack:
        streams = {key: stack.enter_context((output / f"{key}.jsonl").open("wb")) for key in FILES}

        def write(key, row):
            streams[key].write(encode(row) + b"\n")
            counts[key] += 1

        for path in files:
            if source.is_dir() and not path.resolve(strict=True).is_relative_to(source):
                raise ValueError("source file escapes the corpus directory")
            name = path.name if source.is_file() else path.relative_to(source).as_posix()
            emitted = False
            for doc, chunks in extract(path.read_bytes(), name):
                emitted = True
                write("documents", doc)
                for chunk in chunks:
                    write("restricted_chunks" if chunk["safety_class"] == "clinical_restricted" else "chunks", chunk)
            empty_sources += not emitted
    if not counts["documents"]:
        raise ValueError("no supported corpus sections found")
    manifest = {
        "format": FORMAT, "chunker_version": VERSION, "status": "staging_only",
        "source_files": len(files), "empty_sources": empty_sources,
        "files": {key: {"count": counts[key], "sha256": file_hash(output / f"{key}.jsonl")} for key in FILES},
    }
    manifest["bundle_id"] = stable_id("corpus", manifest)
    (output / "manifest.json").write_bytes(encode(manifest) + b"\n")
    return manifest


def verify_bundle(folder: Path) -> dict:
    manifest = json.loads((folder / "manifest.json").read_bytes())
    if (manifest["format"], manifest["chunker_version"], manifest["status"]) != (FORMAT, VERSION, "staging_only"):
        raise ValueError("unsupported corpus staging bundle")
    if (set(manifest["files"]) != set(FILES) or manifest["bundle_id"] !=
            stable_id("corpus", {key: val for key, val in manifest.items() if key != "bundle_id"})):
        raise ValueError("corpus manifest fingerprint mismatch")
    documents, chunk_ids, linked = {}, set(), set()
    for key in FILES:
        path = folder / f"{key}.jsonl"
        info = manifest["files"][key]
        count = 0
        with path.open("rb") as stream:
            digest = hashlib.sha256()
            for line in stream:
                count += 1
                digest.update(line)
                row = json.loads(line)
                if row["review_status"] != REVIEW_STATUS or not portable_source(row["source_name"]):
                    raise ValueError("invalid review status or source locator")
                if key == "documents":
                    identifier = stable_id("document", row["source_name"], row["source_sha256"], row["locator"])
                    if row["id"] != identifier or identifier in documents:
                        raise ValueError("invalid or duplicate document ID")
                    documents[identifier] = row
                else:
                    doc = documents.get(row["document_id"])
                    expected = "research" if key == "chunks" else "clinical_restricted"
                    if not doc or any(row[field] != doc[field] for field in ("source_name", "source_sha256")):
                        raise ValueError("chunk has no matching source document")
                    identifier = stable_id("chunk", VERSION, doc["id"], row["locator"])
                    if row["id"] != identifier or identifier in chunk_ids:
                        raise ValueError("invalid or duplicate chunk ID")
                    if (row["chunker_version"] != VERSION or row["safety_class"] != expected
                            or not row["text"] or row["content_hash"] != sha256(row["text"].encode("utf-8"))):
                        raise ValueError("invalid chunk content or safety partition")
                    chunk_ids.add(identifier)
                    linked.add(doc["id"])
        if count != info["count"] or digest.hexdigest() != info["sha256"]:
            raise ValueError(f"corpus file fingerprint mismatch: {key}")
    if not documents or linked != documents.keys():
        raise ValueError("corpus contains missing or unlinked documents")
    return manifest
