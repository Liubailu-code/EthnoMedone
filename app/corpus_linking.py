"""Suggest version-pinned entity links without making publication decisions."""
import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path

from neo4j import unit_of_work

from app import graph
from app.corpus_bundle import verify_bundle
from app.entity_resolution import normalize
from app.read_context import resolve

_ALIAS_LIMIT = 500_000
_CANDIDATE_LIMIT = 24
_ENTITY_ID = re.compile(r"[HCT][0-9]{7}\Z")
_ALIASES = """MATCH (a:Alias {release_id:$identity})-[:RESOLVES_TO]->(e {release_id:$core})
    RETURN DISTINCT a.normalized AS alias,e.id AS entity_id LIMIT $limit"""


def _token_char(char):
    # CJK names can immediately follow other CJK letters without whitespace.
    return char.isascii() and (char.isalnum() or char == "_")


class AliasMatcher:
    def __init__(self, rows):
        self.ids = defaultdict(set)
        lengths = defaultdict(set)
        for row in rows:
            alias = row["alias"]
            entity = row["entity_id"]
            if not alias or not _ENTITY_ID.fullmatch(entity or "") or not any(c.isalpha() for c in alias):
                continue
            if not 2 <= len(alias) <= 300:
                continue
            self.ids[alias].add(entity)
            if not alias.isascii() or len(alias) >= 4:
                lengths[alias[0]].add(len(alias))
        self.lengths = {char: sorted(sizes, reverse=True) for char, sizes in lengths.items()}

    def mentions(self, text):
        text = normalize(text)
        end = 0
        for start, char in enumerate(text):
            if start < end or (start and _token_char(char) and _token_char(text[start - 1])):
                continue
            for size in self.lengths.get(char, ()):
                stop = start + size
                if stop > len(text):
                    continue
                if stop < len(text) and _token_char(text[stop - 1]) and _token_char(text[stop]):
                    continue
                alias = text[start:stop]
                if alias in self.ids:
                    yield alias
                    end = stop
                    break

    def suggest(self, doc, chunk):
        matched = defaultdict(set)
        for field in ("title", "drug_key"):
            alias = normalize(doc.get(field))
            if alias in self.ids:
                matched[alias].add(field)
        for alias in self.mentions(chunk["text"]):
            matched[alias].add("text")
        ordered = sorted(matched, key=lambda alias: (matched[alias] == {"text"}, -len(alias), alias))
        matches, truncated, remaining = [], False, _CANDIDATE_LIMIT
        for alias in ordered:
            ids = sorted(self.ids[alias])
            if not remaining:
                truncated = True
                break
            matches.append({"alias": alias, "fields": sorted(matched[alias]), "entity_ids": ids[:remaining],
                            "ambiguous": len(ids) > 1, "candidate_count": len(ids)})
            truncated |= len(ids) > remaining
            remaining -= len(ids[:remaining])
        return {"chunk_id": chunk["id"], "content_hash": chunk["content_hash"],
                "document_id": chunk["document_id"], "locator": chunk["locator"],
                "matches": matches, "truncated": truncated}


def _load_matcher(context):
    @unit_of_work(timeout=30)
    def read(tx):
        pinned, _ = resolve(tx, context)
        if not pinned.identity_release_id:
            raise graph.GraphUnavailable("A published identity release is required")
        rows = tx.run(_ALIASES, identity=pinned.identity_release_id, core=pinned.core_release_id,
                      limit=_ALIAS_LIMIT + 1)
        return pinned, AliasMatcher(_bounded_aliases(rows))

    with graph.session() as handle:
        return handle.execute_read(read)


def _bounded_aliases(rows):
    for position, row in enumerate(rows, 1):
        if position > _ALIAS_LIMIT:
            raise ValueError("Published alias table exceeds the local matching budget")
        yield row


def _rows(path, expected_hash):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for line in stream:
            digest.update(line)
            yield json.loads(line)
    if digest.hexdigest() != expected_hash:
        raise ValueError("Corpus bundle changed during candidate generation")


def suggest_bundle(folder: Path, *, context=None) -> dict:
    manifest = verify_bundle(folder)
    pinned, matcher = _load_matcher(context)
    files = manifest["files"]
    docs = {row["id"]: row for row in _rows(folder / "documents.jsonl", files["documents"]["sha256"])}
    suggestions = [matcher.suggest(docs[row["document_id"]], row)
                   for row in _rows(folder / "chunks.jsonl", files["chunks"]["sha256"])]
    return {"format": "ethnomedone-link-candidates-v1", "status": "unreviewed", "bundle_id": manifest["bundle_id"],
            "read_context": pinned.dict(), "counts": {"chunks": len(suggestions),
            "with_candidates": sum(bool(row["matches"]) for row in suggestions),
            "ambiguous": sum(any(match["ambiguous"] for match in row["matches"]) for row in suggestions),
            "truncated": sum(row["truncated"] for row in suggestions)}, "suggestions": suggestions}
