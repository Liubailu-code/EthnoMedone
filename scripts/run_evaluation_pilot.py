"""Run a frozen development pilot or reviewed holdout; never fall back to auto mode."""

import argparse
import json
import math
import random
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

from pydantic import Field, ValidationError, model_validator

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import graph, hybrid_retrieval, tools
from app.config import ROOT
from app.corpus import sha256
from app.interactive_agent import InteractiveResearchAgent, langgraph_available, reviewed_text_enabled
from app.read_context import InvalidContext
from scripts.check_holdout import (BoundaryAnswer, Development, EntityAnswer, Gold, Holdout, PublishedContext,
                                   Question, RetrievalAnswer, StrictManifest, StructureAnswer, Token, _load,
                                   _query_key, check_published_references, preflight)
from scripts.evaluate_retrieval import score


class PilotCase(StrictManifest):
    case_id: Token
    family_id: Token
    question: Question
    gold: Gold


class Pilot(StrictManifest):
    dataset_id: Token
    format: str = Field(pattern=r"^ethnomed-pilot-v1$")
    context: PublishedContext
    cases: list[PilotCase] = Field(min_length=16, max_length=16)

    @model_validator(mode="after")
    def validate_cases(self):
        if (Counter(c.gold.layer for c in self.cases) != dict.fromkeys(("entity", "structure", "retrieval", "boundary"), 4)
                or len({c.case_id for c in self.cases}) != 16
                or len({_query_key(c.question) for c in self.cases} - {""}) != 16):
            raise ValueError("the pilot requires four distinct questions per layer")
        return self


def _item_ids(rows):
    result = []
    for row in rows:
        item = row.get("item", row)
        result.extend(value for key in ("id", "compound_id", "target_id", "herb_id")
                      if isinstance(value := item.get(key), str) and re.fullmatch(r"[HCT][0-9]{7}", value))
    return sorted(set(result))


def _source_ids(citations):
    return sorted({cid for citation in citations if
                   isinstance(cid := (citation.get("record") or {}).get("id"), str)})


def _observe(calls):
    def collect(name, args, result):
        values = args.model_dump()
        entity_inputs = [values[key] for key in ("herb_id", "first_id", "second_id", "compound_id", "target_id", "entity_id")
                         if key in values]
        entity_inputs.extend(values.get("herb_ids", []))
        entity_inputs.extend(values.get("entity_ids", []))
        calls.append({
            "tool": name, "status": result.get("status", "ok"), "resolution": result.get("resolution"),
            "entity_ids": _item_ids(result.get("items", [])),
            "input_entity_ids": sorted(set(entity_inputs)),
            "total": result.get("total"), "distinct_targets": result.get("distinct_targets"),
            "source_record_ids": _source_ids(result.get("citations", [])),
            "ranked_chunks": [item["chunk_id"] for item in result.get("citations", []) if item.get("chunk_id")],
        })
    return collect


_RESOLUTION = {"unique_exact": "unique", "ambiguous": "ambiguous", "no_match": "not_found"}
_STRUCTURAL = {"intersection": {"compare_herbs", "compare_many_herbs"}, "target_summary": {"summarize_herb_targets"},
               "activity_filter": {"summarize_herb_targets"}, "reverse_query": {"reverse_compound", "reverse_target"}}


def attribution(gold, result, calls):
    guard = result.get("guard", {})
    if result.get("degraded") or guard.get("category") in {"availability", "budget"}:
        return "engineering_error"
    if guard.get("reason") in {"non_verbatim_claim", "judge_rejected"}:
        return "generation_blocked"
    if isinstance(gold, BoundaryAnswer):
        if result["status"] != "refused" or result["citations"]:
            return "manual_review"
        if guard.get("category") == gold.reason or (gold.reason == "missing_evidence"
                and any(c["resolution"] == "no_match" for c in calls)):
            return "expected_refusal_observed"
        return "manual_review"
    if isinstance(gold, EntityAnswer):
        resolutions = [c for c in calls if c["tool"] in {"search_herbs", "resolve_entity"}]
        if len(resolutions) == 1 and resolutions[0]["resolution"] in _RESOLUTION:
            observed = resolutions[0]
            if _RESOLUTION[observed["resolution"]] != gold.resolution or set(observed["entity_ids"]) != set(gold.entity_ids):
                return "entity_mismatch"
            return "entity_tool_match_pending_review"
    if isinstance(gold, StructureAnswer):
        matches = [c for c in calls if c["tool"] in _STRUCTURAL[gold.query_type]]
        if not matches:
            return "expected_tool_not_observed"
        last = matches[-1]
        total = last["distinct_targets"] if gold.query_type == "target_summary" else last["total"]
        if total == gold.total and set(gold.required_entity_ids) <= set(last["entity_ids"]):
            return "structure_tool_match_pending_review"
    return "manual_review"


def retrieval_probe(case, context, *, k, embedding=None):
    request = hybrid_retrieval.RetrievalRequest(query=case.question, limit=k, text_release_id=context.text_release_id,
        mode="hybrid" if embedding else "lexical", **(embedding.model_dump() if embedding else {}))
    pinned = context.model_dump(exclude={"text_release_id", "model_revision"})
    started = time.perf_counter()
    result = hybrid_retrieval.search(request, context=pinned, diagnostics=True)
    elapsed = round((time.perf_counter() - started) * 1000, 2)
    if result["status"] != "ok" or result["text_release_id"] != context.text_release_id or result["read_context"] != pinned:
        raise ValueError("retrieval probe did not return the frozen releases")
    gold = case.gold.judgments
    positives = {chunk for chunk, grade in gold.items() if grade}
    ranked = [item["chunk_id"] for item in result["items"]]
    candidates = result["candidate_chunk_ids"]
    diagnosis = ("candidate_recall_miss" if not positives.intersection(candidates) else
                 "outside_top_k" if not positives.intersection(ranked) else "positive_evidence_retrieved")
    metrics = score(ranked, gold, k, ndcg_k=k)
    metrics["ndcg_at_k"] = metrics.pop(f"ndcg_at_{k}")
    return {"arm": "retrieval_probe", "stage": diagnosis, "candidate_chunk_ids": candidates, "ranked_chunks": ranked,
            "coverage_warnings": result["coverage_warnings"], "metrics": metrics, "timing_ms": elapsed}


def run(plan, *, agent, k, dimensions, live=False, vectors=None, seed=20261208):
    vectors = vectors or {}
    context = plan.context
    pinned = context.model_dump(exclude={"text_release_id", "model_revision"})
    retrieval_ids = {case.case_id for case in plan.cases if case.gold.layer == "retrieval"}
    if set(vectors) not in (set(), retrieval_ids) or any(
        vector.model_revision != context.model_revision or len(vector.query_vector) != dimensions for vector in vectors.values()
    ):
        raise ValueError("query vectors must cover exactly the retrieval cases and match the frozen model")
    ordered = list(plan.cases)
    random.Random(seed).shuffle(ordered)
    rows, review = [], []
    for case in ordered:
        gold = case.gold
        is_retrieval = isinstance(gold, RetrievalAnswer)
        embedding = vectors.get(case.case_id)
        key = {"case_id": case.case_id, "layer": gold.layer}
        if is_retrieval:
            rows.append({**key, **retrieval_probe(case, context, k=k, embedding=embedding)})
        arms = (("llm",) if live else ()) if is_retrieval else (("offline", "llm") if live else ("offline",))
        if is_retrieval:
            rows.append({**key, "arm": "offline", "stage": "not_supported"})
        for mode in arms:
            calls = []
            with tools.observe_evaluation_tools(_observe(calls)):
                result = agent.run(case.question, mode=mode, top_k=k, read_context=pinned,
                                   query_embedding=embedding if mode == "llm" else None,
                                   text_release_id=context.text_release_id if mode == "llm" and is_retrieval else None,
                                   allow_reviewed_text=is_retrieval)
            guard = result.get("guard", {})
            observed = result.get("read_context")
            early = guard.get("category") in {"clinical", "injection", "contract", "availability", "budget"}
            if observed != pinned and not (observed is None and early and result["status"] == "refused"):
                raise ValueError("agent did not return the frozen graph releases")
            text = result.get("text_release_id")
            if text is not None and text != context.text_release_id:
                raise ValueError("agent text release changed; batch discarded")
            if is_retrieval and mode == "llm" and not early and text != context.text_release_id:
                raise ValueError("LLM retrieval run did not pin the frozen text release")
            rows.append({**key, "arm": mode, "stage": attribution(gold, result, calls), "status": result["status"],
                         "guard": guard, "answer_source_records": _source_ids(result["citations"]),
                         "answer_chunk_ids": [c["chunk_id"] for c in result["citations"] if c.get("chunk_id")],
                         "citation_count": len(result["citations"]),
                         "tool_observations": calls, "timing_ms": result.get("timing_ms"), "usage": result.get("usage", {})})
            review.append({**key, "arm": mode, "answer": result["answer"], "gold": gold.model_dump(),
                           "question": case.question, "citation_ids": [c["id"] for c in result["citations"]],
                           "review": {"answer_correct": None, "citations_support_answer": None}})
    return rows, review


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[(row["arm"], row["layer"])].append(row)
    report = []
    for (arm, layer), group in sorted(groups.items()):
        times = sorted(row["timing_ms"] for row in group if type(row.get("timing_ms")) in (int, float))
        usage = [row["usage"] for row in group if row.get("usage")]
        costs = [u["estimated_cost_usd"] for u in usage if u.get("estimated_cost_usd") is not None]
        metrics = [row["metrics"] for row in group if row.get("metrics")]
        report.append(dict(arm=arm, layer=layer, cases=len(group), stages=dict(Counter(r["stage"] for r in group)),
                           latency_p50_ms=statistics.median(times) if times else None,
                           latency_p95_ms=times[math.ceil(len(times) * 0.95) - 1] if times else None,
                           **{key: sum(u.get(key, 0) for u in usage) for key in ("model_calls", "input_tokens", "output_tokens")},
                           estimated_cost_usd=sum(costs) if costs else None, cases_with_cost_estimate=len(costs),
                           retrieval_metrics={key: statistics.mean(row[key] for row in metrics)
                                              for key in ("recall_at_k", "ndcg_at_k", "mrr_at_k")} if metrics else None))
    return report


def _write_json(path, payload):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("output", type=Path, help="new output directory under runtime/")
    parser.add_argument("--development", type=Path, help="required for formal holdouts")
    parser.add_argument("--holdout", action="store_true")
    parser.add_argument("--synthetic", action="store_true")
    parser.add_argument("--live", action="store_true", help="enable real LLM calls")
    parser.add_argument("--allow-external-sharing", action="store_true")
    parser.add_argument("--vectors", type=Path, help="local JSON: case_id -> QueryEmbedding")
    parser.add_argument("--k", type=int, choices=range(1, 11), default=4)
    args = parser.parse_args(argv)
    output = args.output.resolve()
    if output == ROOT / "runtime" or not output.is_relative_to(ROOT / "runtime") or output.exists() or not output.parent.is_dir():
        parser.error("choose a new directory directly under an existing runtime directory")
    if args.holdout and (args.synthetic or not args.development):
        parser.error("formal holdouts require a development inventory and a research release")
    if args.live and (args.synthetic or not args.allow_external_sharing):
        parser.error("real calls require a research release and explicit external-sharing approval")
    try:
        agent = InteractiveResearchAgent()
        if args.live and not (agent.adapter.configured and langgraph_available() and reviewed_text_enabled()):
            raise ValueError("real model or reviewed text sharing is not configured")
        plan, digest = _load(args.plan, Holdout if args.holdout else Pilot)
        development_hash = None
        if args.holdout:
            inventory, development_hash = _load(args.development, Development)
            preflight(plan, inventory)
        verified = check_published_references(plan, synthetic=args.synthetic)
        vectors, vectors_hash = {}, None
        if args.vectors:
            with args.vectors.open("rb") as stream:
                raw = stream.read(32 * 1024 * 1024 + 1)
            if len(raw) > 32 * 1024 * 1024:
                raise ValueError("query vector file exceeds the size budget")
            vectors = {key: hybrid_retrieval.QueryEmbedding.model_validate(value) for key, value in json.loads(raw).items()}
            vectors_hash = sha256(raw)
        if args.holdout and args.live and not vectors:
            raise ValueError("formal hybrid evaluation requires fixed, precomputed query vectors")
        rows, review = run(plan, agent=agent, k=args.k, dimensions=verified["text_snapshot"]["embedding_dimensions"],
                           live=args.live, vectors=vectors)
        report = {"batch_format": "ethnomed-evaluation-batch-v1", "dataset_id": plan.dataset_id,
                  "dataset_sha256": digest, "development_sha256": development_hash, "vectors_sha256": vectors_hash,
                  "data_kind": verified["core_data_kind"], "context": plan.context.model_dump(), "k": args.k,
                  "formal_holdout_input": args.holdout, "live_requested": args.live, "answer_quality_scored": False,
                  "llm_model": agent.adapter.config.model if args.live else None,
                  "text_mode": "hybrid" if vectors else "lexical", "summary": summarize(rows), "cases": rows}
        ballot = None
        if args.holdout and args.live:
            from scripts.score_holdout import prepare_ballot
            ballot = prepare_ballot(report, review)
        output.mkdir()
        _write_json(output / "report.json", report)
        _write_json(output / ("blind-review.json" if ballot else "review-queue.json"), ballot or review)
    except (ValidationError, InvalidContext, graph.GraphUnavailable, OSError, AttributeError):
        parser.exit(2, "Invalid evaluation input, unavailable release, or local output error.\n")
    except ValueError as exc:
        parser.exit(2, f"Evaluation stopped: {exc}\n")
    finally:
        graph.close()
    print(json.dumps({key: report[key] for key in ("data_kind", "live_requested", "answer_quality_scored", "summary")}, indent=2))


if __name__ == "__main__":
    main()
