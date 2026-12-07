import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import graph, hybrid_retrieval as hybrid, interactive_agent, tools
from app.corpus_bundle import build_bundle
from app.main import app
from app.text_indexes import EmbeddingBundle, ensure_indexes, import_embeddings
from app.text_release import CorpusReview, publish, resolve_text


def test_lexical_syntax_is_data_and_rrf_deduplicates():
    assert hybrid.lexical_query('fit青石图谱" : *') == '"fit" OR "青石" OR "石图" OR "图谱"'
    assert hybrid.lexical_query("*:*") == ""
    assert hybrid.fuse(["b", "a", "b"], ["c", "a"]) == ["a", "b", "c"]


@pytest.mark.parametrize("overrides", [
    {"mode": "hybrid"},
    {"mode": "vector", "model_revision": "fixture", "query_vector": [0, 0]},
    {"query_vector": [1, 0]},
    {"entity_ids": ["not-an-id"]},
    {"doc_kinds": ["unknown"]},
])
def test_invalid_request_is_rejected(overrides):
    with pytest.raises(ValidationError):
        hybrid.RetrievalRequest.model_validate({"query": "fixture", **overrides})


def test_local_api_is_opt_in_and_guard_runs_before_database(monkeypatch):
    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    monkeypatch.delenv("NEO4J_PASSWORD", raising=False)
    monkeypatch.delenv("ETHNOMED_TEXT_RETRIEVAL", raising=False)
    client = TestClient(app)
    assert client.post("/api/retrieve", json={"query": "research"}).status_code == 409
    assert client.get("/api/retrieve", params={"q": "research", "entity_ids": "H0000001"}).status_code == 409
    monkeypatch.setenv("ETHNOMED_TEXT_RETRIEVAL", "1")
    assert client.get("/api/retrieve", params={"q": "research", "entity_ids": "invalid"}).status_code == 422
    assert client.post("/api/retrieve", json={"query": "推荐剂量"}).json()["status"] == "refused"
    assert client.get("/api/retrieve", params={"q": "research"}).status_code == 503


@pytest.mark.skipif(os.getenv("ETHNOMED_GRAPH_TESTS") != "1", reason="Requires isolated synthetic Neo4j")
def test_live_hybrid_scope_dense_modes_and_historical_citation(tmp_path, monkeypatch):
    from scripts.synthetic_demo import generate, install

    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    monkeypatch.setenv("ETHNOMED_TEXT_RETRIEVAL", "1")
    root = tmp_path / "graph"
    v1, v2 = generate(root)
    install(root)
    core = v2["core_release_id"]
    ensure_indexes()
    source = tmp_path / "scope.md"
    source.write_text("# First\n青石甲文\n# Second\n青石乙文\n# Dosage\n青石隔离文", encoding="utf-8")
    folder = tmp_path / "bundle"
    manifest = build_bundle(source, folder)
    chunks = [json.loads(line) for line in (folder / "chunks.jsonl").read_bytes().splitlines()]
    first, second = chunks
    approved = [{"chunk_id": row["id"], "content_hash": row["content_hash"], "entity_ids": [f"H000000{i}"],
                 "use_basis": "synthetic fixture"} for i, row in enumerate(chunks, start=1)]
    review = {"bundle_id": manifest["bundle_id"], "core_release_id": core, "reviewer": uuid4().hex}
    with graph.session() as handle:
        previous = handle.execute_read(lambda tx: resolve_text(tx, core))
    release = publish(folder, CorpusReview.model_validate({**review, "approved_chunks": approved}),
                      expected_current=previous["id"] if previous else None)["release_id"]
    model = "fixture-" + uuid4().hex
    import_embeddings(core, EmbeddingBundle.model_validate({
        "text_release_id": release, "model_revision": model, "dimensions": 3,
        "rows": [{"chunk_id": row["id"], "content_hash": row["content_hash"], "vector": vector}
                 for row, vector in zip(chunks, [[0, 1, 0], [1, 0, 0]])],
    }))
    client = TestClient(app)
    filters = {**v2, "q": "青石", "entity_ids": "H0000001"}
    lexical = client.get("/api/retrieve", params=filters)
    assert lexical.status_code == 200, lexical.text
    assert [item["chunk_id"] for item in lexical.json()["items"]] == [first["id"]]
    assert client.get("/api/retrieve", params={**filters, "doc_kinds": "pubmed_abstract"}).json()["items"] == []
    assert client.get("/api/retrieve", params={**filters, "entity_ids": "H9999999"}).json()["items"] == []
    assert client.get("/api/retrieve", params={**v1, "q": "青石", "text_release_id": release}).status_code == 409
    body = {"query": "青石", "entity_ids": ["H0000001"], "limit": 1, "mode": "hybrid",
            "model_revision": model, "query_vector": [1, 0, 0]}
    response = client.post("/api/retrieve", params=v2, json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["strategy"] == "graph-rrf" and result["dense_strategy"] == "exact"
    citation = result["items"][0]
    assert citation["chunk_id"] == first["id"]
    assert client.post("/api/retrieve", params=v2, json={**body, "model_revision": "unknown"}).status_code == 503
    assert client.post("/api/retrieve", params=v2, json={**body, "query_vector": [1, 0]}).status_code == 503

    monkeypatch.setattr(hybrid, "EXACT_SCOPE_LIMIT", 0)
    fallback = hybrid.search(hybrid.RetrievalRequest(**body), context=v2)
    assert fallback["dense_strategy"] == "ann_postfiltered"
    assert [item["chunk_id"] for item in fallback["items"]] == [first["id"]]
    monkeypatch.setattr(hybrid, "MAX_POOL", 1)
    limited = hybrid.search(hybrid.RetrievalRequest(**{**body, "mode": "vector"}), context=v2)
    assert limited["items"] == [] and "ann_filtered_coverage" in limited["coverage_warnings"]

    class SwitchDuringChat:
        configured = True
        replacement = None

        def chat(self, messages, *, tools, max_tokens):
            if self.replacement is None:
                self.replacement = publish(
                    folder, CorpusReview.model_validate({**review, "approved_chunks": [approved[1]]}),
                    expected_current=release,
                )["release_id"]
                message = {"tool_calls": [{"id": "lookup", "type": "function", "function": {
                    "name": "search_evidence_hybrid", "arguments": '{"entity_ids":["H0000001"]}',
                }}]}
            else:
                output = json.loads(messages[-1]["content"])
                assert output["text_release_id"] == release and output["strategy"] == "graph-rrf"
                assert output["citations"] == [{"id": citation["id"], "text": citation["text"]}]
                message = {"content": json.dumps({"claims": [{"text": citation["text"], "citation_ids": [citation["id"]]}]})}
            return SimpleNamespace(payload={"choices": [{"message": message}]})

    monkeypatch.setattr(hybrid, "MAX_POOL", 512)
    monkeypatch.setattr(hybrid, "EXACT_SCOPE_LIMIT", 200)
    monkeypatch.setenv("ETHNOMED_AGENT_TEXT_SHARING", "1")
    from app.publication import switch
    switch(v2, reason="synthetic agent retrieval")
    provider = SwitchDuringChat()
    agent = interactive_agent.InteractiveResearchAgent(adapter=provider)
    result = agent.run("青石", mode="llm", query_embedding=hybrid.QueryEmbedding(model_revision=model, query_vector=[1, 0, 0]))
    assert result["status"] == "completed" and result["citations"] == [citation]
    assert result["trace"][0]["tool"] == tools.REVIEWED_TEXT_TOOL
    current = client.get("/api/retrieve", params={**v2, "q": "青石"}).json()
    assert current["text_release_id"] == provider.replacement
    assert [item["chunk_id"] for item in current["items"]] == [second["id"]]
    assert client.get("/api/evidence/" + citation["id"]).json() == citation
