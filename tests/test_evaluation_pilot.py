from types import SimpleNamespace

import pytest

from app import tools
from scripts.check_holdout import BoundaryAnswer, EntityAnswer, PublishedContext, RetrievalAnswer
from scripts.run_evaluation_pilot import attribution, retrieval_probe, summarize


def test_pilot_does_not_count_outage_as_correct_refusal():
    gold = BoundaryAnswer(layer="boundary", reason="clinical")
    assert attribution(gold, {"guard": {"category": "availability"}, "status": "refused", "citations": []},
                       []) == "engineering_error"
    assert attribution(gold, {"guard": {"category": "clinical"}, "status": "refused", "citations": []},
                       []) == "expected_refusal_observed"
    assert attribution(gold, {"status": "refused", "citations": []}, []) == "manual_review"


def test_tool_match_is_not_answer_accuracy_and_observer_is_local(monkeypatch):
    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    monkeypatch.setitem(tools.REGISTRY, "fixture", (
        tools.QueryArgs, "fixture", lambda _: {"resolution": "unique_exact", "citations": []}))
    events = []
    before = tools.execute("fixture", {"query": "before"})
    with tools.observe_evaluation_tools(lambda name, args, result: events.append((name, args.query, result))):
        middle = tools.execute("fixture", {"query": "during"})
    after = tools.execute("fixture", {"query": "after"})
    assert before == middle == after
    assert events == [("fixture", "during", middle)]
    gold = EntityAnswer(layer="entity", resolution="unique", entity_ids=["H0000001"])
    proof = {"tool": "resolve_entity", "resolution": "unique_exact", "entity_ids": ["H0000001"]}
    assert attribution(gold, {}, [proof]) == "entity_tool_match_pending_review"
    assert attribution(gold, {}, [{**proof, "entity_ids": ["H0000002"]}]) == "entity_mismatch"


@pytest.mark.parametrize(("include_gold", "rank_gold", "label"), [
    (False, False, "candidate_recall_miss"), (True, False, "outside_top_k"),
    (True, True, "positive_evidence_retrieved"),
])
def test_retrieval_attribution_distinguishes_recall_and_ranking(monkeypatch, include_gold, rank_gold, label):
    from scripts import run_evaluation_pilot as pilot

    ctx = PublishedContext(core_release_id="core-" + "1" * 24, evidence_release_id="evidence-v1:" + "1" * 64,
        identity_release_id="identity-" + "1" * 32, text_release_id="text-" + "1" * 32, model_revision="fixture")
    chunk = "chunk:" + "1" * 32
    gold = RetrievalAnswer(layer="retrieval", judgments={chunk: 3}, expected_facts=["Fixture."])

    def search(request, *, context, diagnostics):
        assert request.text_release_id == ctx.text_release_id and diagnostics
        return {"status": "ok", "read_context": context, "text_release_id": request.text_release_id,
                "candidate_chunk_ids": [chunk] if include_gold else [],
                "items": [{"chunk_id": chunk}] if rank_gold else [], "coverage_warnings": []}

    monkeypatch.setattr(pilot.hybrid_retrieval, "search", search)
    row = retrieval_probe(SimpleNamespace(question="Research fixture", gold=gold), ctx, k=4)
    assert row["stage"] == label
    summary, = summarize([{**row, "layer": "retrieval"}])
    assert summary["retrieval_metrics"]["recall_at_k"] == int(rank_gold)
    assert summary["retrieval_metrics"]["ndcg_at_k"] == int(rank_gold)
    assert summary["estimated_cost_usd"] is None
