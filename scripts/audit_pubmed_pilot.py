"""Audit a local PubMed staging bundle without publishing it.

The output is a machine-checkable intake record. Human license, entity-link,
and safety decisions remain required before creating a CorpusReview.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import ROOT
from app.corpus import PUBMED_FORMAT, PUBMED_ID, encode, sha256
from app.corpus_bundle import verify_bundle


def _load(path: Path) -> tuple[dict[str, Any], str]:
    raw = path.read_bytes()
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain an object")
    return value, sha256(raw)


def _candidate_counts(candidate: dict, bundle: Path, manifest: dict) -> dict[str, int]:
    if (candidate.get("format") != "ethnomedone-link-candidates-v1" or candidate.get("status") != "unreviewed"
            or candidate.get("bundle_id") != manifest["bundle_id"]):
        raise ValueError("link candidate manifest does not match the bundle")
    context = candidate.get("read_context")
    if (not isinstance(context, dict) or set(context) != {"core_release_id", "identity_release_id", "evidence_release_id"}
            or not re.fullmatch(r"core-[0-9a-f]{24}", str(context["core_release_id"]))
            or not re.fullmatch(r"identity-[0-9a-f]{32}", str(context["identity_release_id"]))
            or (context["evidence_release_id"] is not None
                and not re.fullmatch(r"evidence-v1:[0-9a-f]{64}", str(context["evidence_release_id"])))):
        raise ValueError("invalid link candidate release context")
    suggestions = candidate.get("suggestions")
    if not isinstance(suggestions, list) or len(suggestions) != manifest["files"]["chunks"]["count"]:
        raise ValueError("link candidate chunk count does not match the bundle")
    expected = {}
    with (bundle / "chunks.jsonl").open("rb") as stream:
        for line in stream:
            row = json.loads(line)
            expected[row["id"]] = (row["document_id"], row["content_hash"], row["locator"])
    counts = {"chunks": len(suggestions), "with_candidates": 0, "ambiguous": 0, "truncated": 0}
    for row in suggestions:
        if (not isinstance(row, dict) or not isinstance(row.get("chunk_id"), str)
                or expected.pop(row["chunk_id"], None) != (row.get("document_id"), row.get("content_hash"), row.get("locator"))):
            raise ValueError("entity link candidates do not match the research chunks")
        matches = row.get("matches")
        if not isinstance(matches, list) or not isinstance(row.get("truncated"), bool):
            raise ValueError("invalid link candidate details")
        for match in matches:
            if (not isinstance(match, dict) or type(match.get("candidate_count")) is not int
                    or match.get("ambiguous") is not (match["candidate_count"] > 1)
                    or not isinstance(match.get("entity_ids"), list) or not match["entity_ids"]
                    or not all(isinstance(key, str) and re.fullmatch(r"[HCT][0-9]{7}", key) for key in match["entity_ids"])
                    or len(set(match["entity_ids"])) != len(match["entity_ids"])
                    or len(match["entity_ids"]) > match["candidate_count"]
                    or (len(match["entity_ids"]) < match["candidate_count"] and not row["truncated"])):
                raise ValueError("invalid entity match in link candidates")
        counts["with_candidates"] += bool(matches)
        counts["ambiguous"] += any(match["ambiguous"] for match in matches)
        counts["truncated"] += row["truncated"]
    if candidate.get("counts") != counts or any(type(n) is not int for n in candidate["counts"].values()):
        raise ValueError("link candidate counts do not match the suggestions")
    return counts


def audit(staging: Path, bundle: Path, links: Path, output: Path) -> dict[str, Any]:
    target = output.resolve()
    if (output.is_symlink() or target.is_relative_to(bundle.resolve())
            or target in (staging.resolve(), links.resolve())):
        raise ValueError("audit output must be separate from the input files and bundle")
    if output.exists():
        raise FileExistsError(output)
    payload, staging_hash = _load(staging)
    records = payload.get("records")
    selected = payload.get("selected_pmids")
    if (payload.get("format") != PUBMED_FORMAT or payload.get("status") != "staging_only"
            or not isinstance(records, list) or not isinstance(selected, list)):
        raise ValueError("PubMed input is not a completed staging collection")
    if (not 200 <= len(records) <= 500 or len(records) != len(selected)
            or not all(isinstance(pmid, str) and PUBMED_ID.fullmatch(pmid) for pmid in selected)
            or len(set(selected)) != len(selected)):
        raise ValueError("PubMed PMID list is invalid")
    if not all(isinstance(row, dict) for row in records) or [row.get("pmid") for row in records] != selected:
        raise ValueError("PubMed records are out of order or incomplete")
    query = payload.get("request", {}).get("query")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("PubMed collection is missing its query")
    abstract_hashes = []
    for row in records:
        if not all(row.get(key) for key in ("title", "abstract_sections", "parser_revision", "collected_at")):
            raise ValueError("Every selected PMID must have a title and abstract")
        sections = row["abstract_sections"]
        abstract_hash = sha256(encode(sections))
        if row.get("abstract_sha256") != abstract_hash:
            raise ValueError(f"abstract checksum mismatch for PMID {row.get('pmid')}")
        abstract_hashes.append(abstract_hash)
    bundle_manifest = verify_bundle(bundle)
    docs = {}
    with (bundle / "documents.jsonl").open("rb") as stream:
        for line in stream:
            doc = json.loads(line)
            docs[doc["external_id"]] = doc
    if set(docs) != set(selected) or any(
        docs[row["pmid"]]["source_sha256"] != staging_hash
        or docs[row["pmid"]]["abstract_sha256"] != row["abstract_sha256"] for row in records
    ):
        raise ValueError("staging source does not match the bundle documents")
    candidate, candidate_hash = _load(links)
    counts = _candidate_counts(candidate, bundle, bundle_manifest)
    suggestions = candidate["suggestions"]
    pmid_by_document = {row["id"]: pmid for pmid, row in docs.items()}
    strata = {"candidates": [], "ambiguous": [], "no_match": []}
    for row in sorted(suggestions, key=lambda row: sha256(row["chunk_id"].encode())):
        group = "no_match" if not row["matches"] else (
            "ambiguous" if any(match["ambiguous"] for match in row["matches"]) else "candidates"
        )
        if len(strata[group]) < 10:
            strata[group].append({"pmid": pmid_by_document[row["document_id"]], "chunk_id": row["chunk_id"],
                                  "locator": row["locator"]})
    retractions = Counter(row.get("retraction_status", "unknown") for row in records)
    result = {
        "format": "ethnomedone-pubmed-pilot-audit-v1",
        "status": "pending_manual_review",
        "audited_at": datetime.now(timezone.utc).isoformat(),
        "source": {
            "format": payload.get("format"),
            "query": query,
            "query_sha256": sha256(query.encode()),
            "staging_sha256": staging_hash,
            "search_count": payload.get("search_count"),
            "selected": len(selected),
            "with_abstract": sum(bool(row["abstract_sections"]) for row in records),
            "without_abstract": sum(not bool(row["abstract_sections"]) for row in records),
            "abstract_sha256": sha256(encode(abstract_hashes)),
            "parser_revisions": sorted({row["parser_revision"] for row in records}),
        },
        "retraction_status_counts": dict(sorted(retractions.items())),
        "bundle": {
            "bundle_id": bundle_manifest["bundle_id"],
            "chunker_version": bundle_manifest["chunker_version"],
            "manifest_sha256": sha256((bundle / "manifest.json").read_bytes()),
            "documents": bundle_manifest["files"]["documents"]["count"],
            "research_chunks": bundle_manifest["files"]["chunks"]["count"],
            "restricted_chunks": bundle_manifest["files"]["restricted_chunks"]["count"],
        },
        "entity_link_candidates": {
            "read_context": candidate.get("read_context"),
            **counts,
            "candidate_manifest_sha256": candidate_hash,
        },
        "review_gates": {
            "license": "pending",
            "field_completeness": "passed",
            "entity_linking": "pending",
            "human_sample_review": "pending",
            "retraction_review": "source_check_passed" if set(retractions) == {"no_notice_in_record"} else "pending",
        },
        "manual_review_sample": strata,
        "publishable": False,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    # A hard link publishes the complete file and fails if a competing writer won.
    with NamedTemporaryFile(dir=output.parent, delete_on_close=False) as temp:
        temp.write(encode(result) + b"\n")
        temp.close()
        os.link(temp.name, output)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("staging", type=Path)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("links", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    root = (ROOT / "data/ingest-staging").resolve()
    output = args.output.resolve()
    if not output.is_relative_to(root) or output.suffix != ".json" or output in (args.staging.resolve(), args.links.resolve()):
        parser.error("output must be a separate JSON file under data/ingest-staging")
    try:
        result = audit(args.staging, args.bundle, args.links, args.output)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
