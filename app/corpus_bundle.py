"""Immutable staging bundles. This module never connects to Neo4j."""

import hashlib
import json
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from app.corpus import REVIEW_STATUS, SOURCE_SUFFIXES, VERSION, encode, extract, portable_source, sha256, stable_id
from app.graph_bundle import file_hash

FILES = ("documents", "chunks", "restricted_chunks")
FORMAT = "ethnomedone-local-corpus-staging-v1"


def build_bundle(source: Path, output: Path) -> dict:
    source = source.resolve(strict=True)
    target = output.resolve()
    if target == source or (source.is_dir() and target.is_relative_to(source)):
        raise ValueError("bundle output must be separate from the source")
    files = ([source] if source.is_file() else
             sorted(p for p in source.rglob("*") if p.is_file() and p.suffix.lower() in SOURCE_SUFFIXES))
    if not files:
        raise ValueError("no supported corpus files")
    return write_bundle(output, (_extract_file(source, path) for path in files))


def _extract_file(source: Path, path: Path):
    if source.is_dir() and not path.resolve(strict=True).is_relative_to(source):
        raise ValueError("source file escapes the corpus directory")
    name = path.name if source.is_file() else path.relative_to(source).as_posix()
    yield from extract(path.read_bytes(), name)


def write_bundle(output: Path, sources, *, pdf_source: dict | None = None) -> dict:
    """Only expose a complete verified bundle, even if extraction is interrupted."""
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent, prefix=".corpus-") as folder:
        candidate = Path(folder) / "bundle"
        candidate.mkdir()
        _serialize_bundle(candidate, sources, pdf_source=pdf_source)
        manifest = verify_bundle(candidate)
        if output.exists() or output.is_symlink():
            raise FileExistsError(output)
        candidate.rename(output)
        return manifest


def _serialize_bundle(output: Path, sources, *, pdf_source: dict | None) -> None:
    counts = Counter()
    source_count = empty_sources = 0
    with ExitStack() as stack:
        streams = {key: stack.enter_context((output / f"{key}.jsonl").open("wb")) for key in FILES}

        def write(key, row):
            streams[key].write(encode(row) + b"\n")
            counts[key] += 1

        for records in sources:
            source_count += 1
            emitted = False
            for doc, chunks in records:
                emitted = True
                write("documents", doc)
                for chunk in chunks:
                    write("restricted_chunks" if chunk["safety_class"] == "clinical_restricted" else "chunks", chunk)
            empty_sources += not emitted
    if not counts["documents"]:
        raise ValueError("no supported corpus sections found")
    manifest = {
        "format": FORMAT, "chunker_version": VERSION, "status": "staging_only",
        "source_files": source_count, "empty_sources": empty_sources,
        "files": {key: {"count": counts[key], "sha256": file_hash(output / f"{key}.jsonl")} for key in FILES},
    }
    if pdf_source is not None:
        manifest["pdf_source"] = pdf_source
    manifest["bundle_id"] = stable_id("corpus", manifest)
    (output / "manifest.json").write_bytes(encode(manifest) + b"\n")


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


def select_bundle_rows(folder: Path, manifest: dict, key: str, ids: set[str]) -> dict:
    """Read chosen rows and recheck file integrity against the verified manifest."""
    if key not in FILES:
        raise ValueError("unknown corpus partition")
    digest = hashlib.sha256()
    rows = {}
    with (folder / f"{key}.jsonl").open("rb") as stream:
        for line in stream:
            digest.update(line)
            row = json.loads(line)
            if row["id"] in ids:
                rows[row["id"]] = row
    if digest.hexdigest() != manifest["files"][key]["sha256"]:
        raise ValueError(f"corpus {key} changed during approval validation")
    return rows
