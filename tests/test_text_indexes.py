import json
import os
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app import graph
from app.corpus_bundle import build_bundle
from app.read_context import InvalidContext
from app.text_indexes import FULLTEXT, VECTOR, EmbeddingBundle, ensure_indexes, import_embeddings, prepare_fulltext
from app.text_release import CorpusReview, publish


def _bundle(vector):
    return {
        "text_release_id": "text-" + "0" * 32, "model_revision": "fixture-v1", "dimensions": 3,
        "rows": [{"chunk_id": "chunk:" + "0" * 32, "content_hash": "a" * 64, "vector": vector}],
    }


@pytest.mark.parametrize("vector", [[1.0], [0.0, 0.0, 0.0], [float("inf"), 0, 0], [1e100, 0, 0],
                                    [True, 0, 0], [1e-50, 0, 0]])
def test_embedding_import_rejects_invalid_cosine_vectors(vector):
    with pytest.raises(ValidationError):
        EmbeddingBundle.model_validate(_bundle(vector))


def test_optional_indexes_do_not_block_core_readiness():
    indexes = [{"name": name, "state": "ONLINE"} for name in graph.REQUIRED_INDEXES]
    assert graph.index_readiness(indexes + [{"name": FULLTEXT, "state": "FAILED"}]) == (True, [])
    indexes[0]["state"] = "POPULATING"
    assert graph.index_readiness(indexes) == (False, [])


@pytest.mark.skipif(os.getenv("ETHNOMED_GRAPH_TESTS") != "1", reason="Requires isolated synthetic Neo4j")
def test_live_text_indexes_and_embedding_consistency(tmp_path):
    from scripts.synthetic_demo import generate, install

    fixture = tmp_path / "graph"
    v1, v2 = generate(fixture)
    install(fixture)
    core = v2["core_release_id"]
    states = ensure_indexes()
    assert states == ensure_indexes() == {FULLTEXT: "ONLINE", VECTOR: "ONLINE"}
    source = tmp_path / "bilingual.md"
    source.write_text("# Demo\n青石图谱 bilingual-graph\n## Dosage\n隔离暗号 restricted-marker", encoding="utf-8")
    folder = tmp_path / "bundle"
    manifest = build_bundle(source, folder)
    chunk = json.loads((folder / "chunks.jsonl").read_bytes())
    review = CorpusReview.model_validate({
        "bundle_id": manifest["bundle_id"], "core_release_id": core, "reviewer": uuid4().hex,
        "approved_chunks": [{"chunk_id": chunk["id"], "content_hash": chunk["content_hash"],
                             "entity_ids": ["H0000001"], "use_basis": "synthetic fixture"}],
    })
    with graph.session() as handle:
        current = handle.execute_read(lambda tx: tx.run(
            "MATCH (s:TextState {id:$core}) RETURN s.release_id AS id", core=core).single())
    release = publish(folder, review, expected_current=current["id"] if current else None)["release_id"]
    with graph.session() as handle:
        def lookup(tx, query):
            return [row["id"] for row in tx.run("""CALL db.index.fulltext.queryNodes($index,$term)
                YIELD node WHERE node.release_id=$release RETURN node.id AS id""", index=FULLTEXT, term=query, release=release)]

        assert handle.execute_read(lookup, "青石") == [chunk["id"]]
        assert handle.execute_read(lookup, "bilingual") == [chunk["id"]]
        assert handle.execute_read(lookup, "隔离暗号") == []
    # Reproduce a legacy publication that predates the index label.
    with graph.session() as handle:
        handle.execute_write(lambda tx: tx.run(
            "MATCH (c:Chunk {release_id:$id}) REMOVE c:PublishedTextChunk", id=release).consume())
        assert handle.execute_read(lookup, "青石") == []
    assert prepare_fulltext(core, release)["indexed_chunks"] == 1
    with graph.session() as handle:
        assert handle.execute_read(lookup, "青石") == [chunk["id"]]
    assert publish(folder, review)["already_published"]

    raw = _bundle([1.0, 0.0, 0.0])
    raw["text_release_id"] = release
    raw["rows"][0].update(chunk_id=chunk["id"])
    with pytest.raises(ValueError, match="content hashes"):
        import_embeddings(core, EmbeddingBundle.model_validate(raw))
    raw["rows"][0].update(content_hash=chunk["content_hash"])
    bundle = EmbeddingBundle.model_validate(raw)
    with pytest.raises(InvalidContext):
        import_embeddings(v1["core_release_id"], bundle)
    assert import_embeddings(core, bundle) == import_embeddings(core, bundle)
    raw["rows"][0]["vector"] = [0.0, 1.0, 0.0]
    with pytest.raises(ValueError, match="different content"):
        import_embeddings(core, EmbeddingBundle.model_validate(raw))
    with graph.session() as handle:
        hit = handle.execute_read(lambda tx: tx.run("""CALL db.index.vector.queryNodes($index,500,$vector)
            YIELD node,score WHERE node.release_id=$id AND node.model_revision=$model
            RETURN node.chunk_id AS id,score""", index=VECTOR, vector=[1.0, 0.0, 0.0], id=release,
            model=bundle.model_revision).single())
    assert hit["id"] == chunk["id"] and hit["score"] == pytest.approx(1)
