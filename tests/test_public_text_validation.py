import pytest

from app.corpus_bundle import verify_bundle
from scripts import verify_public_text as validation


def test_development_notes_keep_provenance_and_resolved_entity_links(tmp_path, monkeypatch):
    taxa = {identifier: latin for _, identifier, latin, _ in validation.BOTANICAL_ENTRIES}
    context = {"core_release_id": "core-" + "1" * 24}

    def read(name, *, context, herb_id, limit):
        assert name == "herb" and limit == 1 and "core_release_id" in context
        return {"items": [{"item": {"latin_name": taxa[herb_id] + " Authority"}}]}

    monkeypatch.setattr(validation.graph, "read", read)
    bundle = tmp_path / "bundle"
    chunks, entities, review = validation.prepare(bundle, context)
    manifest = verify_bundle(bundle)
    assert manifest["files"]["documents"]["count"] == len(entities) == 4
    assert manifest["files"]["chunks"]["count"] == len(chunks) == 8
    assert manifest["files"]["restricted_chunks"]["count"] == 0
    for (_, _, title, index) in validation.CASES:
        row = chunks[title, index]
        linked = next(item for item in review.approved_chunks if row["id"] == item.chunk_id)
        assert linked.entity_ids == [entities[title]] and linked.content_hash == row["content_hash"]


def test_mismatched_species_refuses_before_staging(tmp_path, monkeypatch):
    monkeypatch.setattr(validation.graph, "read", lambda *a, **kw: {
        "items": [{"item": {"latin_name": "Different species"}}]})
    bundle = tmp_path / "bundle"
    with pytest.raises(ValueError, match="no longer matches"):
        validation.prepare(bundle, {"core_release_id": "core-" + "1" * 24})
    assert not bundle.exists()


def test_extended_cases_are_unique_and_backed_by_selected_notes():
    cases = validation.CASES + validation.EXTRA_CASES
    sources = {title: notes for title, _, _, notes in validation.BOTANICAL_ENTRIES + validation.EXTRA_ENTRIES}
    assert len(cases) == len({case[0] for case in cases}) == 24
    assert len({case[1] for case in cases}) == 24
    assert all(0 <= index < len(sources[title]) for _, _, title, index in cases)
