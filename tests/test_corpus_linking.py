import json

import pytest
from pydantic import ValidationError

from app import corpus_linking
from app.corpus_bundle import build_bundle
from app.corpus_linking import AliasMatcher, suggest_bundle
from app.read_context import ReadContext
from app.text_release import CorpusReview


def _matcher(*pairs):
    return AliasMatcher({"alias": alias, "entity_id": identifier} for alias, identifier in pairs)


def test_exact_mentions_preserve_ambiguity_and_ignore_shorter_nested_aliases():
    short, long, other = "\u9ec4\u82a9", "\u6ec7\u9ec4\u82a9", "quercetin"
    matcher = _matcher((short, "H0000001"), (long, "H0000002"), (long, "H0000003"),
                       (other, "C0000001"), ("are", "T0000001"))
    assert list(matcher.mentions(f"study of {long} and QUERCETIN; quercetinase are sugar")) == [long, other]
    result = matcher.suggest({"title": long}, {"text": long, "id": "c", "content_hash": "h",
                                              "document_id": "d", "locator": "L1-L1"})
    assert result["matches"] == [{"alias": long, "fields": ["text", "title"], "ambiguous": True,
                                  "entity_ids": ["H0000002", "H0000003"], "candidate_count": 2}]


def test_candidate_budget_reports_ambiguity_even_when_truncated(monkeypatch):
    monkeypatch.setattr(corpus_linking, "_CANDIDATE_LIMIT", 1)
    matcher = _matcher(("plant", "H0000001"), ("plant", "H0000002"), ("compound", "C0000001"))
    result = matcher.suggest({"title": "plant"}, {"text": "compound", "id": "c", "content_hash": "h",
                                                "document_id": "d", "locator": "L1-L1"})
    assert result["truncated"] and result["matches"][0]["ambiguous"]
    assert result["matches"][0]["entity_ids"] == ["H0000001"]


def test_bundle_excludes_restricted_and_is_not_a_review(monkeypatch, tmp_path):
    source = tmp_path / "book.md"
    source.write_text("# Research\nQuercetin\n# Dosage\nRestricted content", encoding="utf-8")
    folder = tmp_path / "staged"
    manifest = build_bundle(source, folder)
    pinned = ReadContext("core-" + "1" * 24, identity_release_id="identity-" + "2" * 32)
    monkeypatch.setattr(corpus_linking, "_load_matcher", lambda context: (pinned, _matcher(("quercetin", "C0000001"))))
    result = suggest_bundle(folder)
    assert result["bundle_id"] == manifest["bundle_id"]
    assert result["read_context"] == pinned.dict()
    assert result["counts"] == {"chunks": 1, "with_candidates": 1, "ambiguous": 0, "truncated": 0}
    restricted = json.loads((folder / "restricted_chunks.jsonl").read_bytes())
    assert restricted["id"] not in json.dumps(result)
    with pytest.raises(ValidationError):
        CorpusReview.model_validate(result)

    with (folder / "chunks.jsonl").open("ab") as stream:
        stream.write(b"\n")
    with pytest.raises(ValueError):
        suggest_bundle(folder)
