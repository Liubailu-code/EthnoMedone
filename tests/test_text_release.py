import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.corpus_bundle import build_bundle
from app.read_context import InvalidContext
from app.text_release import CorpusReview, prepare_release, publish, resolve_text


def _staged(tmp_path, core):
    source = tmp_path / "synthetic.md"
    source.write_text("# Research\nSynthetic Markdown\n## Dosage\nRestricted fixture\n# More\nOther text", encoding="utf-8")
    folder = tmp_path / "corpus"
    manifest = build_bundle(source, folder)
    first, second = (json.loads(line) for line in (folder / "chunks.jsonl").read_bytes().splitlines())
    restricted = json.loads((folder / "restricted_chunks.jsonl").read_bytes())

    def review(row, links=("H0000001", "C0000001")):
        return {
            "bundle_id": manifest["bundle_id"], "core_release_id": core, "reviewer": "Synthetic reviewer",
            "approved_chunks": [{"chunk_id": row["id"], "content_hash": row["content_hash"],
                                 "use_basis": "Synthetic fixture", "entity_ids": list(links)}],
        }

    return folder, review(first), review(second), review(restricted)


def test_prepare_review_selects_only_explicitly_approved_research(tmp_path):
    folder, review, _, restricted = _staged(tmp_path, "core-" + "0" * 24)
    release = prepare_release(folder, CorpusReview.model_validate(review))
    assert release["chunks"][0]["text"] == "Synthetic Markdown"
    assert [row["entity_id"] for row in release["mentions"]] == ["C0000001", "H0000001"]
    assert len(release["documents"]) == len(release["chunks"]) == 1
    review["approved_chunks"][0]["entity_ids"].reverse()
    assert prepare_release(folder, CorpusReview.model_validate(review)) == release
    with pytest.raises(ValueError, match="research partition"):
        prepare_release(folder, CorpusReview.model_validate(restricted))
    review["approved_chunks"][0]["content_hash"] = "0" * 64
    with pytest.raises(ValueError, match="content"):
        prepare_release(folder, CorpusReview.model_validate(review))
    review["bundle_id"] = "corpus:" + "0" * 32
    with pytest.raises(ValueError, match="does not match"):
        prepare_release(folder, CorpusReview.model_validate(review))
    review["approved_chunks"][0]["entity_ids"] = ["H0000001", "H0000001"]
    with pytest.raises(ValidationError, match="duplicate entity link"):
        CorpusReview.model_validate(review)


@pytest.mark.skipif(os.getenv("ETHNOMED_GRAPH_TESTS") != "1", reason="Requires isolated synthetic Neo4j")
def test_publish_rolls_back_bad_links_and_never_repoints_on_replay(tmp_path):
    from app import graph
    from scripts.synthetic_demo import generate, install

    fixture = tmp_path / "fixture"
    v1, v2 = generate(fixture)
    install(fixture)
    core = v1["core_release_id"]
    folder, first, second, _ = _staged(tmp_path, core)
    first["reviewer"] = second["reviewer"] = "Synthetic reviewer " + uuid4().hex
    first_review = CorpusReview.model_validate(first)
    second_review = CorpusReview.model_validate(second)
    bad = {**second, "approved_chunks": [{**second["approved_chunks"][0], "entity_ids": ["H9999999"]}]}
    missing = CorpusReview.model_validate(bad)
    bad_id = prepare_release(folder, missing)["release_id"]

    def read_current(tx):
        return resolve_text(tx, core)

    with graph.session() as handle:
        original = handle.execute_read(read_current)
    previous = original["id"] if original else None
    a = publish(folder, first_review, expected_current=previous)
    with pytest.raises(ValueError, match="entity endpoints"):
        publish(folder, missing, expected_current=a["release_id"])
    with graph.session() as handle:
        assert handle.execute_read(read_current)["id"] == a["release_id"]
        assert handle.execute_read(lambda tx: tx.run(
            "MATCH (n) WHERE n.release_id=$id OR (n:Snapshot AND n.id=$id) RETURN count(n) AS total", id=bad_id
        ).single()["total"]) == 0
    with pytest.raises(ValueError, match="explicit replacement"):
        publish(folder, second_review)
    b = publish(folder, second_review, expected_current=a["release_id"])
    replay = publish(folder, first_review)
    assert replay["already_published"] and replay["current_release_id"] == b["release_id"]
    assert a["counts"] == b["counts"] == {"documents": 1, "chunks": 1, "mentions": 2}
    with graph.session() as handle:
        assert handle.execute_read(lambda tx: resolve_text(tx, core, a["release_id"]))["id"] == a["release_id"]
        with pytest.raises(InvalidContext):
            handle.execute_read(lambda tx: resolve_text(tx, v2["core_release_id"], a["release_id"]))
        assert handle.execute_read(lambda tx: tx.run("""MATCH (c:Chunk)
            WHERE c.release_id IN $ids AND c.safety_class='clinical_restricted' RETURN count(c) AS total""",
            ids=[a["release_id"], b["release_id"]]).single()["total"]) == 0

    race = Barrier(2)
    candidates = [CorpusReview.model_validate({**row, "reviewer": uuid4().hex}) for row in (first, second)]

    def race_publish(candidate):
        race.wait(timeout=10)
        try:
            return publish(folder, candidate, expected_current=b["release_id"])
        except ValueError as exc:
            assert "explicit replacement" in str(exc)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [result for result in pool.map(race_publish, candidates) if result]
    assert len(results) == 1
    with graph.session() as handle:
        assert handle.execute_read(read_current)["id"] == results[0]["release_id"]
