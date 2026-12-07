"""Evaluate frozen, human-provided retrieval judgments against Neo4j."""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
import unicodedata
from pathlib import Path
from typing import Annotated, Literal

from neo4j import unit_of_work
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import graph, hybrid_retrieval as hybrid
from app.config import ROOT
from app.corpus import sha256
from app.guards import inspect_input
from app.read_context import resolve
from app.text_indexes import index_status
from app.text_release import resolve_text

VersionId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
ChunkId = Annotated[str, StringConstraints(pattern=r"^chunk:[0-9a-f]{32}$")]


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: VersionId
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
    entity_ids: list[hybrid.EntityId] = Field(min_length=1, max_length=8)
    query_embedding: hybrid.QueryEmbedding
    judgments: dict[ChunkId, Literal[0, 1, 2, 3]] = Field(max_length=500)


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset_id: VersionId
    dataset_kind: Literal["synthetic-smoke", "human-reviewed"]
    core_release_id: VersionId
    evidence_release_id: VersionId
    identity_release_id: VersionId
    text_release_id: hybrid.TextId
    cases: list[Case] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def check_cases(self):
        if len({case.id for case in self.cases}) != len(self.cases):
            raise ValueError("duplicate case ID")
        if len({_query_key(case.query) for case in self.cases}) != len(self.cases):
            raise ValueError("duplicate normalized query")
        if any(not any(case.judgments.values()) for case in self.cases):
            raise ValueError("each case must have at least one relevant judged chunk")
        embeddings = {(case.query_embedding.model_revision, len(case.query_embedding.query_vector)) for case in self.cases}
        if len(embeddings) != 1:
            raise ValueError("the plan must fix embedding model revision and dimension")
        return self


def _query_key(query):
    return " ".join(unicodedata.normalize("NFKC", query).casefold().split())


def check_split(plan: Plan, development: Plan) -> None:
    reserved = {_query_key(case.query) for case in development.cases}
    overlaps = [case.id for case in plan.cases if _query_key(case.query) in reserved]
    if overlaps:
        raise ValueError(f"development and evaluation queries overlap: {', '.join(overlaps)}")


_CHUNKS = """MATCH (c:Chunk {release_id:$release})-[:FROM_DOCUMENT]->(d:Document {release_id:$release})
    WHERE c.review_status='approved' AND c.safety_class='research' AND d.review_status='approved'
    OPTIONAL MATCH (e:ChunkEmbedding {release_id:$release,model_revision:$model,chunk_id:c.id})
    RETURN c.id AS id,c.content_hash AS hash,c:PublishedTextChunk AS indexed,
        e.content_hash AS embedding_hash,e.dimensions AS dimensions,size(e.embedding) AS vector_size
    LIMIT $bound"""
_ENTITIES = """UNWIND $ids AS id
    CALL (id) {
        MATCH (n:Herb {release_id:$core,id:id}) RETURN n.id AS known
        UNION ALL
        MATCH (n:Compound {release_id:$core,id:id}) RETURN n.id AS known
        UNION ALL
        MATCH (n:Target {release_id:$core,id:id}) RETURN n.id AS known
    }
    RETURN known"""


def preflight(plan: Plan) -> dict:
    """Check frozen versions and labels before scoring, without reading excerpts."""
    requested = plan.model_dump(include={"core_release_id", "evidence_release_id", "identity_release_id"})
    embedding = plan.cases[0].query_embedding
    model, dimensions = embedding.model_revision, len(embedding.query_vector)

    @unit_of_work(timeout=10)
    def check(tx):
        pinned, core = resolve(tx, requested, require_evidence=True)
        expected_kind = "synthetic" if plan.dataset_kind == "synthetic-smoke" else "private-research-core"
        if core.get("data_kind") != expected_kind:
            raise ValueError(f"dataset_kind requires a {expected_kind} core release")
        text = resolve_text(tx, pinned.core_release_id, plan.text_release_id)
        states = index_status(tx)
        if any(state != "ONLINE" for state in states.values()):
            raise ValueError("text and vector indexes must be online")
        rows = list(tx.run(_CHUNKS, release=plan.text_release_id, model=model, bound=hybrid.MAX_SCOPE + 1))
        chunks = {row["id"] for row in rows}
        if (not chunks or len(rows) != len(chunks) or len(chunks) > hybrid.MAX_SCOPE
                or len(chunks) != json.loads(text["counts_json"])["chunks"]):
            raise ValueError("approved chunk count does not match the text snapshot or retrieval budget")
        if any(not row["indexed"] for row in rows):
            raise ValueError("approved text release needs full-text backfill")
        if any(row["embedding_hash"] != row["hash"] or row["dimensions"] != dimensions
               or row["vector_size"] != dimensions for row in rows):
            raise ValueError("approved chunks are missing matching model vectors or content hashes")
        wanted = {entity for case in plan.cases for entity in case.entity_ids}
        known = {row["known"] for row in tx.run(_ENTITIES, ids=sorted(wanted), core=pinned.core_release_id)}
        for case in plan.cases:
            if not inspect_input(case.query).allowed:
                raise ValueError(f"case {case.id}: query not eligible for ranked retrieval")
            if not case.judgments.keys() <= chunks:
                raise ValueError(f"case {case.id}: judgments contain chunks outside the approved text release")
            if not set(case.entity_ids) <= known:
                raise ValueError(f"case {case.id}: unknown entity in the pinned core")
        return {"core_data_kind": expected_kind, "projection_sha256": text["projection_sha256"],
                "text_release_id": plan.text_release_id, "approved_chunks": len(chunks),
                "cases": len(plan.cases), "entity_count": len(known), "model_revision": model,
                "embedding_dimensions": dimensions, "indexes": states}

    with graph.session() as handle:
        return handle.execute_read(check)


def score(ids: list[str], judgments: dict[str, int], k: int) -> dict:
    unique = list(dict.fromkeys(ids))
    relevant = {chunk for chunk, grade in judgments.items() if grade > 0}

    def dcg(grades):
        return sum((2**grade - 1) / math.log2(rank + 1) for rank, grade in enumerate(grades, 1))

    return {
        "recall_at_k": len(relevant.intersection(unique[:k])) / len(relevant),
        "ndcg_at_10": dcg([judgments.get(chunk, 0) for chunk in unique[:10]])
        / dcg(sorted(judgments.values(), reverse=True)[:10]),
        "mrr_at_k": next((1 / rank for rank, chunk in enumerate(unique[:k], 1) if chunk in relevant), 0.0),
    }


def evaluate(plan: Plan, k: int, *, run_rerank=False, run_search=hybrid.search, reranker=None) -> dict:
    if not 1 <= k <= 20:
        raise ValueError("k must be between 1 and 20")
    context = plan.model_dump(include={"core_release_id", "evidence_release_id", "identity_release_id"})
    arms = [("lexical", "lexical", False, False), ("vector", "vector", False, False),
            ("hybrid", "hybrid", False, False), ("hybrid_graph", "hybrid", True, False)]
    if run_rerank:
        arms.append(("hybrid_rerank", "hybrid", False, True))
    report = {}
    for name, mode, filter_entities, rerank in arms:
        rows = []
        for case in plan.cases:
            args = hybrid.RetrievalRequest(
                query=case.query, text_release_id=plan.text_release_id, limit=max(k, 10), mode=mode,
                entity_ids=case.entity_ids if filter_entities else [], rerank=rerank,
                **(case.query_embedding.model_dump() if mode != "lexical" else {}),
            )
            start = time.perf_counter()
            result = run_search(args, context=context, **({"reranker": reranker} if rerank and reranker is not None else {}))
            elapsed = (time.perf_counter() - start) * 1000
            if (result["status"] != "ok" or result["text_release_id"] != plan.text_release_id
                    or result["read_context"] != context):
                raise RuntimeError(f"case {case.id} / {name} did not return the frozen release")
            ids = [item["chunk_id"] for item in result["items"]]
            cost = result["rerank"]["estimated_cost_usd"] if rerank else 0.0
            rows.append({"case_id": case.id, "ranked_chunks": ids, "latency_ms": elapsed, "rerank_cost_usd": cost,
                         "judged_at_k": sum(chunk in case.judgments for chunk in ids[:k]),
                         "returned_at_k": min(len(ids), k),
                         "coverage_warnings": result["coverage_warnings"], **score(ids, case.judgments, k)})
        costs = [row["rerank_cost_usd"] for row in rows]
        times = sorted(row["latency_ms"] for row in rows)
        returned = sum(row["returned_at_k"] for row in rows)
        report[name] = {
            **{metric: statistics.mean(row[metric] for row in rows) for metric in ("recall_at_k", "ndcg_at_10", "mrr_at_k")},
            "p50_ms": statistics.median(times), "p95_ms": times[math.ceil(0.95 * len(times)) - 1],
            "mean_rerank_cost_usd": None if None in costs else statistics.mean(costs),
            "judged_fraction_at_k": sum(row["judged_at_k"] for row in rows) / returned if returned else None,
            "known_cost_cases": sum(cost is not None for cost in costs), "cases": rows,
        }
    return {"dataset_id": plan.dataset_id, "dataset_kind": plan.dataset_kind, "k": k, "read_context": context,
            "text_release_id": plan.text_release_id, "query_embedding_revision": plan.cases[0].query_embedding.model_revision,
            "cost_scope": "rerank estimate only; caller-supplied embeddings and infrastructure excluded",
            "unjudged_policy": "unjudged chunks are treated as nonrelevant",
            "rerank_arm": "run" if run_rerank else "not_requested", "arms": report}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--output", type=Path)
    modes.add_argument("--check-only", action="store_true")
    parser.add_argument("--development-plan", type=Path, help="reject normalized query overlap")
    parser.add_argument("--k", type=int, choices=range(1, 21), default=10)
    parser.add_argument("--allow-external-rerank", action="store_true")
    args = parser.parse_args()
    if args.check_only and args.allow_external_rerank:
        parser.error("--check-only cannot request external reranking")
    output = args.output.resolve() if args.output else None
    if output is not None and (not output.is_relative_to(ROOT / "reports") or output.exists()):
        parser.error("choose a new output under reports/")
    try:
        payload = args.plan.read_bytes()
        plan = Plan.model_validate_json(payload)
        if args.development_plan:
            check_split(plan, Plan.model_validate_json(args.development_plan.read_bytes()))
        audit = preflight(plan)
        audit["plan_sha256"] = sha256(payload)
        audit["development_overlap_check"] = "passed" if args.development_plan else "not_requested"
        if args.check_only:
            print(json.dumps(audit, ensure_ascii=False, indent=2))
            return
        report = evaluate(plan, args.k, run_rerank=args.allow_external_rerank)
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("x", encoding="utf-8") as stream:
            json.dump({**report, "plan_sha256": audit["plan_sha256"], "preflight": audit}, stream, ensure_ascii=False, indent=2)
        print(f"Evaluated {len(plan.cases)} cases across {len(report['arms'])} arms: {output}")
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, error["loc"])) or "plan" for error in exc.errors(include_input=False))
        parser.exit(1, f"Evaluation rejected: invalid plan fields: {fields}\n")
    except (ValueError, OSError, graph.GraphUnavailable, hybrid.RetrievalUnavailable) as exc:
        parser.exit(1, f"Evaluation rejected: {exc}\n")
    finally:
        graph.close()


if __name__ == "__main__":
    main()
