"""Read-only A/B benchmark of the pre-optimization and current offline Agent paths."""

import argparse
import json
import math
import random
import statistics
import sys
import time
from itertools import chain
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import agent, graph, service, tools
from app.config import ROOT

_DEGREES = """MATCH (h:Herb {release_id:$core})-[r:CONTAINS {release_id:$core}]->(:Compound {release_id:$core})
    RETURN h.id AS id,count(r) AS total ORDER BY total,id"""
_PAIRS = (("黄芩", "黄连"), ("甘草", "苦参"), ("金银花", "连翘"))
_PRIMARY_NAMES = """UNWIND $names AS name
    MATCH (h:Herb {release_id:$core,name:name})
    RETURN name,collect(h.id) AS ids"""
_TOP_K = 6


def baseline_compounds(args):
    """Previous handler from 9976d6a: read compound page in both herb and graph tool."""
    herb = service.herb(args.herb_id, args.limit)
    if not herb:
        return {"error": "unknown_herb", "citations": []}
    return {**service.graph_tool("compounds", {"herb_id": args.herb_id}, args.limit), "herb": herb}


def baseline_compare(args):
    """Previous handler from 9976d6a: read each herb profile for an existence check."""
    if args.first_id == args.second_id or not service.herb(args.first_id, 1) or not service.herb(args.second_id, 1):
        raise ValueError("比较需要两个不同且存在的药材ID")
    return service.graph_tool("compare", {"first_id": args.first_id, "second_id": args.second_id}, args.limit)


def _arms():
    registry = tools.REGISTRY
    return {name: {**registry,
                   "get_compounds": (*registry["get_compounds"][:2], compounds),
                   "compare_herbs": (*registry["compare_herbs"][:2], compare)}
            for name, compounds, compare in (
                ("before", baseline_compounds, baseline_compare),
                ("after", tools.graph_compounds, tools.graph_compare))}


def _workloads(context):
    with graph.session() as session:
        degrees = session.execute_read(lambda tx: [row.data() for row in tx.run(_DEGREES, core=context.core_release_id)])
        primary = session.execute_read(lambda tx: {
            row["name"]: row["ids"] for row in tx.run(
                _PRIMARY_NAMES, core=context.core_release_id, names=list(chain.from_iterable(_PAIRS)))})
    cases = [{"id": f"compounds-{label}", "group": "compounds", "question": f"{row['id']}有哪些成分？",
              "degree": row["total"]} for label, row in (
                  ("low", degrees[0]), ("median", degrees[len(degrees) // 2]), ("high", degrees[-1]))]
    for index, names in enumerate(_PAIRS, 1):
        if any(len(primary.get(name, [])) != 1 for name in names):
            raise ValueError("comparison workload does not have a unique primary-name ID")
        first, second = [primary[name][0] for name in names]
        cases.append({"id": f"compare-{index}", "group": "compare",
                      "question": f"{first}和{second}有哪些共同成分？"})
    return cases


def _ask(case, context, registry):
    with patch.object(tools, "REGISTRY", registry), service.request_scope(context.dict()):
        result = agent.ask(case["question"], "offline", _TOP_K, persist_run=False)
    if result["status"] != "completed" or not result["citations"] or result["read_context"] != context.dict():
        raise ValueError("benchmark did not return a cited answer from the frozen release")
    normalized = {key: value for key, value in result.items() if key not in {"timing_ms", "run_id", "trace"}}
    trace = [{key: value for key, value in step.items() if key != "elapsed_ms"} for step in result["trace"]]
    return normalized, trace


def _pct(before, after):
    return 100 * (before - after) / before if before else None


def _timings(samples):
    ordered = sorted(samples)
    return {"p50_ms": statistics.median(ordered), "p95_ms": ordered[math.ceil(len(ordered) * 0.95) - 1]}


def _summary(entries):
    raw = {arm: list(chain.from_iterable(e["samples_ms"][arm] for e in entries)) for arm in ("before", "after")}
    timings = {arm: _timings(values) for arm, values in raw.items()}
    return {"cases": len(entries), "samples_per_arm": len(raw["before"]), **timings, "improvement_pct": {
        key: _pct(timings["before"][key], timings["after"][key]) for key in timings["before"]}}


def benchmark(*, warmup, repeats):
    if service.backend() != "neo4j":
        raise ValueError("benchmark requires Neo4j")
    arms = _arms()
    with service.request_scope() as context:
        if service.snapshot_kind() != "private-research-core":
            raise ValueError("benchmark only accepts the published real research core")
        cases = _workloads(context)
    records = []
    randomizer = random.Random(20261208)
    for case in cases:
        probes, reads, transactions = {}, {}, {}
        for arm, registry in arms.items():
            with patch.object(graph, "read", wraps=graph.read) as reader, patch.object(graph, "session", wraps=graph.session) as sessions:
                probes[arm] = _ask(case, context, registry)
            reads[arm] = dict((name, sum(c.args[0] == name for c in reader.call_args_list))
                              for name in sorted({c.args[0] for c in reader.call_args_list}))
            transactions[arm] = sessions.call_count
        if probes["before"] != probes["after"]:
            raise ValueError(f"answer, citations or logical tool trace changed: {case['id']}")
        samples = {arm: [] for arm in arms}
        for index in range(warmup + repeats):
            order = list(arms)
            randomizer.shuffle(order)
            for arm in order:
                started = time.perf_counter()
                result = _ask(case, context, arms[arm])
                elapsed = (time.perf_counter() - started) * 1000
                if result != probes["before"]:
                    raise ValueError(f"non-reproducible answer or citations: {case['id']}")
                if index >= warmup:
                    samples[arm].append(elapsed)
        records.append({"workload": case["id"], "group": case["group"], "degree": case.get("degree"),
                        "equivalent_outputs": True, "citations": len(probes["before"][0]["citations"]),
                        "graph_reads": reads, "read_sessions": transactions, "samples_ms": samples})
    summaries = {key: _summary(selected) for key, selected in (
        ("all", records), *((name, [row for row in records if row["group"] == name])
                            for name in ("compounds", "compare")))}
    return {"benchmark": "offline-agent-tool-reads", "baseline": "9976d6a tool handlers",
            "data_kind": "private-research-core", "read_context": context.dict(),
            "scope": "single-client local warm end-to-end deterministic ask; includes pin, tool reads, and citations",
            "external_model_called": False, "answer_accuracy_measured": False,
            "warmup_per_arm_per_workload": warmup, "repeats_per_arm_per_workload": repeats, "top_k": _TOP_K,
            "oracle": "same answer, citations, read context and logical tool trace; only run identity and timing excluded",
            "summaries": summaries, "workloads": records}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--warmup", type=int, default=8, choices=range(1, 21), metavar="1-20")
    parser.add_argument("--repeats", type=int, default=40, choices=range(20, 101), metavar="20-100")
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to(ROOT / "reports") or not output.parent.is_dir() or output.exists():
        parser.error("choose a new report path under reports/")
    try:
        result = benchmark(warmup=args.warmup, repeats=args.repeats)
        with output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    finally:
        graph.close()
    print(json.dumps(result["summaries"], indent=2))


if __name__ == "__main__":
    main()
