import json

import httpx
import pytest
from pydantic import ValidationError

from app import hybrid_retrieval as hybrid
from app.text_rerank import RerankUnavailable, Reranker, configured_reranker
from scripts.evaluate_retrieval import Plan, check_split, evaluate, score

A = "chunk:" + "a" * 32
B = "chunk:" + "b" * 32
RELEASE = "text-" + "0" * 32


@pytest.mark.parametrize("results", [[], [{"index": 2}], [{"index": True}], [{"index": "1"}], [{"index": 0}, {"index": 0}]])
def test_malformed_rerank_positions_are_not_used(results):
    from app.model_adapter import AdapterResult

    class Provider:
        def rerank(self, query, documents, *, top_n):
            assert documents == ["first", "second"]
            return AdapterResult({"results": results}, "rerank", 1)

    with pytest.raises(RerankUnavailable):
        Reranker(Provider()).rank("query", [{"text": "first"}, {"text": "second"}], 2 if len(results) == 2 else 1)


def test_rerank_requires_opt_in_and_hybrid_mode(monkeypatch):
    monkeypatch.delenv("ETHNOMED_RERANK_ENABLED", raising=False)
    with pytest.raises(RerankUnavailable, match="not enabled"):
        configured_reranker()
    with pytest.raises(ValidationError):
        hybrid.RetrievalRequest(query="fixture", rerank=True)
    with pytest.raises(hybrid.RetrievalUnavailable, match="not enabled"):
        hybrid.search(hybrid.RetrievalRequest(query="fixture", mode="hybrid", model_revision="test",
                                             query_vector=[1, 0], rerank=True))


def test_rerank_wire_contract_only_sends_query_and_excerpts():
    from app.model_adapter import ModelAdapter, ModelConfig

    def respond(request):
        assert request.url.path == "/v2/rerank"
        assert json.loads(request.content) == {
            "model": "demo", "query": "fixture", "documents": ["one", "two"], "top_n": 1,
        }
        return httpx.Response(200, json={"results": [{"index": 1}]})

    candidates = [{"id": A, "text": "one", "locator": "private"}, {"id": B, "text": "two", "locator": "private"}]
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        adapter = ModelAdapter(ModelConfig(base_url="https://example.invalid/v2", model="demo", api_key="fixture"), client=client)
        ranked, summary = Reranker(adapter, 0.01).rank("fixture", candidates, 1)
    assert ranked == [candidates[1]] and summary["estimated_cost_usd"] is None


def test_evaluate_keeps_labels_and_release_constant_between_arms():
    assert score([B, A, A], {A: 2, B: 1}, 2) == pytest.approx({
        "recall_at_k": 1, "ndcg_at_10": 0.79670758099, "mrr_at_k": 1,
    })
    assert score([B, A], {A: 1}, 1)["mrr_at_k"] == 0
    plan = Plan.model_validate({
        "dataset_id": "smoke", "dataset_kind": "synthetic-smoke", "core_release_id": "core",
        "evidence_release_id": "evidence", "identity_release_id": "identity", "text_release_id": RELEASE,
        "cases": [{"id": "one", "query": "fixture", "entity_ids": ["H0000001"],
                   "query_embedding": {"model_revision": "test", "query_vector": [1, 0]}, "judgments": {A: 1}}],
    })
    calls = []

    def fake(args, *, context):
        calls.append(args)
        return {"items": [{"chunk_id": A}] if args.entity_ids else [{"chunk_id": B}, {"chunk_id": A}],
                "read_context": context, "text_release_id": RELEASE, "status": "ok", "coverage_warnings": [],
                "rerank": {"estimated_cost_usd": None}}

    local = evaluate(plan, 1, run_search=fake)
    assert len(calls) == 4 and not any(arg.rerank for arg in calls)
    assert local["rerank_arm"] == "not_requested"
    assert local["arms"]["hybrid"]["recall_at_k"] == 0
    assert local["arms"]["hybrid_graph"]["recall_at_k"] == 1
    assert local["arms"]["hybrid"]["judged_fraction_at_k"] == 0
    assert local["arms"]["hybrid_graph"]["judged_fraction_at_k"] == 1
    full = evaluate(plan, 2, run_search=fake, run_rerank=True)
    assert calls[-1].rerank and not calls[-1].entity_ids
    assert full["arms"]["hybrid_rerank"]["mean_rerank_cost_usd"] is None
    assert full["arms"]["hybrid_rerank"]["known_cost_cases"] == 0
    assert all(arg.limit == 10 and arg.text_release_id == RELEASE for arg in calls)


def test_split_check_rejects_word_case_and_full_width_overlap():
    case = {"id": "dev", "query": "Ｆｉｘｔｕｒｅ  Test", "entity_ids": ["H0000001"],
            "query_embedding": {"model_revision": "test", "query_vector": [1, 0]}, "judgments": {A: 1}}
    payload = {"dataset_id": "test", "dataset_kind": "synthetic-smoke", "core_release_id": "core",
               "evidence_release_id": "evidence", "identity_release_id": "identity", "text_release_id": RELEASE}
    near = {**case, "id": "holdout", "query": "fixture test"}
    with pytest.raises(ValidationError, match="duplicate normalized query"):
        Plan.model_validate({**payload, "cases": [case, near]})
    dev = Plan.model_validate({**payload, "cases": [case]})
    held = Plan.model_validate({**payload, "cases": [near]})
    with pytest.raises(ValueError, match="overlap: holdout"):
        check_split(held, dev)
    check_split(Plan.model_validate({**payload, "cases": [{**near, "query": "a different question"}]}), dev)
