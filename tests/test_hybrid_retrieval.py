import json
import os
import subprocess
import sys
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


@pytest.mark.parametrize("verified", [0, 2])
def test_exact_dense_validates_scope_and_ranks_in_one_query(verified):
    calls = []

    def run(query, params):
        calls.append((query, params))
        return SimpleNamespace(single=lambda: {"verified": verified, "ids": ["two", "one"]})

    tx = SimpleNamespace(run=run)
    request = hybrid.RetrievalRequest(query="fixture", mode="vector", model_revision="fixture",
                                     query_vector=[1.0, 0.0], limit=1)
    args = (tx, request, {"release": "pinned"}, {"one": "hash-a", "two": "hash-b"})
    if verified:
        assert hybrid._dense(*args) == (["two", "one"], "exact", False)
    else:
        with pytest.raises(hybrid.RetrievalUnavailable, match="missing or incompatible"):
            hybrid._dense(*args)
    (query, params), = calls
    assert "e.content_hash=row.hash" in query and "ORDER BY score DESC,id" in query
    assert params["expected"] == [{"id": "one", "hash": "hash-a"}, {"id": "two", "hash": "hash-b"}]
    assert (params["release"], params["model"], params["dimensions"], params["budget"]) == ("pinned", "fixture", 2, 4)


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
    monkeypatch.delenv("ETHNOMED_QUERY_EMBEDDING_ENABLED", raising=False)
    client = TestClient(app, client=("127.0.0.1", 50000))
    assert client.post("/api/retrieve", json={"query": "research"}).status_code == 409
    assert client.get("/api/retrieve", params={"q": "research", "entity_ids": "H0000001"}).status_code == 409
    assert client.get("/api/retrieve", params={"q": "research", "include_graph_context": True}).status_code == 409
    monkeypatch.setenv("ETHNOMED_TEXT_RETRIEVAL", "1")
    assert client.get("/api/retrieve", params={"q": "research", "entity_ids": "invalid"}).status_code == 422
    assert client.post("/api/retrieve", json={"query": "推荐剂量"}).json()["status"] == "refused"
    assert client.get("/api/retrieve", params={"q": "research"}).status_code == 503


def test_report_text_is_opt_in_and_requires_a_compatible_release(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from app import main, service
    from app.audit import AuditStore
    from app.read_context import ReadContext
    from app.workflows import ResearchReportWorkflow

    workflow = ResearchReportWorkflow(AuditStore(tmp_path / "report.sqlite"))
    monkeypatch.setattr(main.app.state, "report_workflow", workflow, raising=False)
    monkeypatch.setenv("ETHNOMED_REPORT_ENGINE", "deterministic")
    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    monkeypatch.setattr(service, "request_scope", lambda *_: nullcontext(ReadContext("core-1", "ev-1", "id-1")))
    monkeypatch.delenv("ETHNOMED_TEXT_RETRIEVAL", raising=False)
    client = TestClient(app, client=("127.0.0.1", 50000))
    path = "/api/workflows/reports"
    payload = {"question": "reviewed fixture", "subjects": ["H0000001"], "include_reviewed_text": True}
    assert client.get(f"{path}/options").json() == {"reviewed_text_enabled": False, "reviewed_text_modes": [], "llm_draft_enabled": False}
    assert client.post(path, json=payload).status_code == 409
    monkeypatch.setenv("ETHNOMED_TEXT_RETRIEVAL", "1")
    monkeypatch.setenv("ETHNOMED_BACKEND", "sqlite-baseline")
    assert client.post(path, json=payload).status_code == 409
    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    assert client.get(f"{path}/options").json() == {"reviewed_text_enabled": True, "reviewed_text_modes": ["lexical"], "llm_draft_enabled": False}
    assert client.post(path, json={**payload, "question": "x" * 301}).status_code == 422
    assert client.post(path, json={**payload, "include_reviewed_text": "true"}).status_code == 422
    pending = client.post(path, json={**payload, "operation_key": "review-key"}).json()
    assert pending["status"] == "planning"
    assert client.post(path, json={**payload, "text_mode": "hybrid"}).status_code == 503
    assert client.post(path, json={**payload, "text_mode": "hybrid", "include_reviewed_text": False}).status_code == 422
    assert client.post(path, json={**payload, "draft_mode": "llm"}).status_code == 409
    assert client.post(path, json={**payload, "draft_mode": "llm", "include_reviewed_text": False}).status_code == 422
    assert client.post(path, json={**payload, "operation_key": "review-key", "text_mode": "hybrid"}).status_code == 409
    assert client.post(path, json={**payload, "operation_key": "review-key", "include_reviewed_text": False}).status_code == 409
    run_path = f"{path}/{pending['run_id']}"
    monkeypatch.setattr(hybrid, "pin_text_release", lambda core: None)
    assert client.post(f"{run_path}/resume", json={}).status_code == 503
    assert client.get(run_path).json() == pending
    graph_only = client.post(path, json={**payload, "include_reviewed_text": False}).json()
    assert graph_only["status"] == "gathering" and "text_release_id" not in graph_only


@pytest.mark.skipif(os.getenv("ETHNOMED_GRAPH_TESTS") != "1", reason="Requires isolated synthetic Neo4j")
@pytest.mark.parametrize("mode", ["lexical", "hybrid", "hybrid-rerank"])
def test_report_pins_reviewed_text_through_clarification_and_approval(tmp_path, monkeypatch, mode):
    import httpx
    from app import main, query_embeddings, report_workflow
    from app.audit import AuditStore
    from app.model_adapter import ModelAdapter, ModelConfig
    from app.publication import switch
    from app.text_rerank import Reranker
    from app.workflows import ResearchReportWorkflow
    from scripts.synthetic_demo import generate, install

    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    monkeypatch.setenv("ETHNOMED_TEXT_RETRIEVAL", "1")
    monkeypatch.setenv("ETHNOMED_REPORT_ENGINE", "deterministic")
    root = tmp_path / "graph"
    _, v2 = generate(root)
    install(root)
    switch(v2, reason="synthetic report text fixture")
    core = v2["core_release_id"]
    ensure_indexes()
    source = tmp_path / "report-fixture.md"
    source.write_text("# First\n青石甲记录\n# Second\n青石乙记录", encoding="utf-8")
    folder = tmp_path / "bundle"
    manifest = build_bundle(source, folder)
    chunks = [json.loads(line) for line in (folder / "chunks.jsonl").read_bytes().splitlines()]
    approved = [{"chunk_id": row["id"], "content_hash": row["content_hash"], "entity_ids": [f"H000000{i}"],
                 "use_basis": "synthetic fixture"} for i, row in enumerate(chunks, start=1)]
    review = {"bundle_id": manifest["bundle_id"], "core_release_id": core, "reviewer": uuid4().hex}
    release = publish(folder, CorpusReview.model_validate({**review, "approved_chunks": approved}),
                      expected_current=hybrid.pin_text_release(core))["release_id"]
    calls = []

    def provider(request):
        payload = json.loads(request.content)
        calls.append(request.url.path)
        if request.url.path == "/v1/embeddings":
            assert payload == {"model": "fixture-embedding", "input": ["青石"], "dimensions": 3}
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0, 0.0]}]})
        assert request.url.path == "/v1/rerank"
        assert payload == {"model": "fixture-rerank", "query": "青石", "documents": ["青石甲记录"], "top_n": 1}
        return httpx.Response(200, json={"results": [{"index": 0}]})

    mock_provider = httpx.Client(transport=httpx.MockTransport(provider))
    monkeypatch.setattr(query_embeddings, "shared_model_adapter", lambda config: ModelAdapter(config, client=mock_provider))
    for name, value in {"ETHNOMED_QUERY_EMBEDDING_ENABLED": "1", "EMBEDDING_BASE_URL": "https://fixture.invalid/v1",
                        "EMBEDDING_MODEL": "fixture-embedding", "EMBEDDING_MODEL_REVISION": "report-fixture-v1",
                        "EMBEDDING_DIMENSIONS": "3", "EMBEDDING_API_KEY": "report-fixture-key"}.items():
        monkeypatch.setenv(name, value)
    reranker = Reranker(ModelAdapter(ModelConfig(base_url="https://fixture.invalid/v1", model="fixture-rerank",
                                                api_key="report-fixture-key"), client=mock_provider))
    monkeypatch.setattr(report_workflow, "configured_reranker", lambda: reranker)
    if mode != "lexical":
        vectors = EmbeddingBundle.model_validate({"text_release_id": release, "model_revision": "report-fixture-v1",
            "dimensions": 3, "rows": [{"chunk_id": row["id"], "content_hash": row["content_hash"],
                                       "vector": [1.0, 0.0, 0.0]} for row in chunks]})
        import_embeddings(core, vectors)
    store = AuditStore(tmp_path / "report.sqlite")
    monkeypatch.setattr(main.app.state, "report_workflow", ResearchReportWorkflow(store), raising=False)
    client = TestClient(app, client=("127.0.0.1", 50000))
    result = client.post("/api/workflows/reports", json={"question": "青石", "subjects": ["同名药"],
                                                         "include_reviewed_text": True, "text_mode": mode})
    assert result.status_code == 200
    path = f"/api/workflows/reports/{result.json()['run_id']}"
    plan = client.post(f"{path}/resume", json={}).json()
    assert plan["status"] == "gathering" and plan["text_release_id"] == release and plan["read_context"] == v2
    waiting = client.post(f"{path}/resume", json={}).json()
    assert waiting["status"] == "waiting_input" and waiting["evidence"] == []
    assert calls == []
    replacement = publish(folder, CorpusReview.model_validate({**review, "approved_chunks": [approved[1]]}),
                          expected_current=release)["release_id"]
    assert replacement != release and hybrid.pin_text_release(core) == replacement
    gathering = client.post(f"{path}/resume", json={"clarification": ["H0000001"]}).json()
    assert gathering["status"] == "gathering"
    if mode != "lexical":
        with monkeypatch.context() as changed:
            changed.setenv("EMBEDDING_MODEL_REVISION", "incompatible-change")
            assert client.post(f"{path}/resume", json={}).status_code == 503
            assert client.get(path).json() == gathering
            assert calls == []
    scope = client.post(f"{path}/resume", json={}).json()
    assert scope["status"] == "waiting_scope_review" and scope["read_context"] == v2
    appendix = scope["reviewed_text"]
    expected = {"lexical": "graph-lexical", "hybrid": "graph-rrf", "hybrid-rerank": "graph-rrf-rerank"}
    assert appendix["text_release_id"] == release and appendix["strategy"] == expected[mode]
    if mode != "lexical":
        assert appendix["ranking"] == scope["text_ranking"]
        assert appendix["dense_strategy"] == "exact"
        assert calls == ["/v1/embeddings"] + (["/v1/rerank"] if mode == "hybrid-rerank" else [])
        assert "query_vector" not in json.dumps(scope) and "report-fixture-key" not in json.dumps(scope)
    else:
        assert calls == []
    assert scope["trace"][-1]["tool"] == tools.REVIEWED_TEXT_TOOL
    text_id, = appendix["citation_ids"]
    excerpt = next(item for item in scope["evidence"] if item["id"] == text_id)
    assert excerpt["chunk_id"] == chunks[0]["id"]
    assert client.get(f"/api/evidence/{text_id}").json() == excerpt
    approve = {"reviewer": "fixture reviewer", "content_hash": scope["scope_hash"]}
    assert client.post(f"{path}/scope-approval", json=approve).status_code == 200
    draft = client.post(f"{path}/resume", json={}).json()
    assert draft["report"]["reviewed_text"] == appendix
    assert text_id in draft["report"]["citation_ids"]
    assert all(text_id not in claim["citation_ids"] for claim in draft["report"]["claims"])
    tampered = {**draft, "evidence": [{**item, "text": "Altered"} if item["id"] == text_id else item for item in draft["evidence"]]}
    store.update_run(draft["run_id"], tampered)
    approve["content_hash"] = draft["report_hash"]
    assert client.post(f"{path}/final-approval", json=approve).status_code == 409
    store.update_run(draft["run_id"], draft)
    assert client.post(f"{path}/final-approval", json=approve).status_code == 200
    assert client.post(f"{path}/resume", json={}).json()["status"] == "completed"

    result = client.post("/api/workflows/reports", json={"question": "青石", "subjects": ["H0000001"],
                                                         "include_reviewed_text": True}).json()
    new_path = f"/api/workflows/reports/{result['run_id']}/resume"
    client.post(new_path, json={}).raise_for_status()
    new_scope = client.post(new_path, json={}).json()
    assert new_scope["reviewed_text"]["text_release_id"] == replacement
    assert new_scope["reviewed_text"]["citation_ids"] == []
    mock_provider.close()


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
    approved[1]["entity_ids"].append("C0000001")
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
    client = TestClient(app, client=("127.0.0.1", 50000))
    filters = {**v2, "q": "青石", "entity_ids": "H0000001"}
    lexical = client.get("/api/retrieve", params=filters)
    assert lexical.status_code == 200, lexical.text
    assert [item["chunk_id"] for item in lexical.json()["items"]] == [first["id"]]
    assert "graph_context" not in lexical.json()
    expanded = client.get("/api/retrieve", params={**filters, "include_graph_context": True})
    assert expanded.status_code == 200, expanded.text
    context = expanded.json()["graph_context"]
    assert expanded.json()["items"] == lexical.json()["items"]
    assert context["evidence_release_id"] == v2["evidence_release_id"]
    assert context["seed_entity_ids"] == ["H0000001"] and len(context["relations"]) == 2
    for edge in context["relations"]:
        assert edge["subject_id"] == "H0000001" and edge["predicate"] == "CONTAINS"
        assert edge["matched_entity_ids"] == ["H0000001"] and edge["text_chunk_ids"] == [first["id"]]
        citation_read = client.get("/api/evidence/" + edge["evidence_id"]).json()
        assert citation_read["source_version"] == v2["evidence_release_id"]
        assert citation_read["record"]["id"] == edge["source_record_id"]
    empty = client.get("/api/retrieve", params={**filters, "include_graph_context": True, "entity_ids": "H9999999"})
    assert empty.json()["graph_context"]["status"] == "no_seeds"
    filtered = client.get("/api/retrieve", params={**filters, "include_graph_context": True, "entity_ids": "H0000002"})
    assert filtered.json()["graph_context"]["seed_entity_ids"] == ["H0000002"]
    assert all(edge["subject_id"] == "H0000002" for edge in filtered.json()["graph_context"]["relations"])
    compound = client.get("/api/retrieve", params={**filters, "include_graph_context": True, "entity_ids": "C0000001"})
    compound_context = compound.json()["graph_context"]
    assert compound_context["seed_entity_ids"] == ["C0000001"]
    ct = next(edge for edge in compound_context["relations"] if edge["predicate"] == "HAS_TARGET_ASSOCIATION")
    assert (ct["subject_id"], ct["object_id"]) == ("C0000001", "T0000001")
    assert client.get("/api/evidence/" + ct["evidence_id"]).json()["observation"]["activity_relation"] == "<"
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

    from app.model_adapter import AdapterResult
    from app.text_rerank import Reranker
    from scripts.evaluate_retrieval import Plan, evaluate, preflight

    class SyntheticReranker:
        def rerank(self, query, documents, *, top_n):
            assert query == "青石"
            assert set(documents) == {"青石甲文", "青石乙文"}
            preferred = documents.index("青石甲文")
            indices = [preferred, 1 - preferred][:top_n]
            return AdapterResult({"results": [{"index": idx} for idx in indices],
                                  "meta": {"billed_units": {"search_units": 1}}}, "rerank", 1)

    reranker = Reranker(SyntheticReranker(), 0.01)
    monkeypatch.delenv("ETHNOMED_RERANK_ENABLED", raising=False)
    assert client.post("/api/retrieve", params=v2, json={**body, "rerank": True}).status_code == 503
    monkeypatch.setattr(hybrid, "configured_reranker", lambda: reranker)
    reranked = client.post("/api/retrieve", params=v2, json={
        **body, "entity_ids": [], "rerank": True, "include_graph_context": True,
    }).json()
    assert reranked["strategy"] == "graph-rrf-rerank" and reranked["items"] == [citation]
    assert reranked["graph_context"]["seed_entity_ids"] == ["H0000001"]
    assert reranked["rerank"]["estimated_cost_usd"] == pytest.approx(0.01)

    plan = Plan.model_validate({**v2, "dataset_id": "two-chunk-smoke", "dataset_kind": "synthetic-smoke",
                                "text_release_id": release, "cases": [
        {"id": "one", "query": "青石", "entity_ids": body["entity_ids"], "judgments": {first["id"]: 2},
         "query_embedding": {key: body[key] for key in ("model_revision", "query_vector")}}]})
    assert preflight(plan)["approved_chunks"] == 2
    from app.config import ROOT
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(plan.model_dump_json(), encoding="utf-8")
    check = subprocess.run(
        [sys.executable, str(ROOT / "scripts/evaluate_retrieval.py"), str(plan_path), "--check-only"],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert check.returncode == 0, check.stderr
    audit = json.loads(check.stdout)
    assert audit["approved_chunks"] == 2 and audit["text_release_id"] == release
    assert audit["development_overlap_check"] == "not_requested"
    assert "青石" not in check.stdout
    invalid = plan.model_dump()
    invalid["dataset_kind"] = "human-reviewed"
    with pytest.raises(ValueError, match="private-research-core"):
        preflight(Plan.model_validate(invalid))
    invalid["dataset_kind"] = "synthetic-smoke"
    invalid["cases"][0]["query_embedding"]["model_revision"] = "not-installed"
    with pytest.raises(ValueError, match="missing matching model"):
        preflight(Plan.model_validate(invalid))
    invalid["cases"][0]["query_embedding"]["model_revision"] = model
    invalid["cases"][0]["judgments"] = {"chunk:" + "0" * 32: 1}
    with pytest.raises(ValueError, match="outside the approved text release"):
        preflight(Plan.model_validate(invalid))
    invalid["cases"][0]["judgments"] = {first["id"]: 2}
    invalid["cases"][0]["entity_ids"] = ["H9999999"]
    with pytest.raises(ValueError, match="unknown entity"):
        preflight(Plan.model_validate(invalid))
    report = evaluate(plan, 1, run_rerank=True, reranker=reranker)
    assert set(report["arms"]) == {"lexical", "vector", "hybrid", "hybrid_graph", "hybrid_rerank"}
    assert report["arms"]["vector"]["recall_at_k"] == 0
    assert report["arms"]["hybrid_graph"]["recall_at_k"] == report["arms"]["hybrid_rerank"]["recall_at_k"] == 1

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
    monkeypatch.setenv("ETHNOMED_RESEARCH_ENGINE", "pydanticai")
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
