"""Score a frozen formal batch after independent blind answer review."""

import argparse
import json
import random
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import Field, ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import ROOT
from app.corpus import encode, sha256
from scripts.check_holdout import Holdout, StrictManifest, Token, _load

_BALLOT = "ethnomed-blind-review-v1"
_CAUSES = Literal["entity_mismatch", "retrieval_miss", "ranking_error", "generation_error",
                  "citation_mismatch", "refusal_error", "undetermined"]


class Mark(StrictManifest):
    answer_correct: bool
    citation_verdict: Literal["supported", "unsupported", "not_applicable"]
    primary_failure: _CAUSES | None


class ReviewItem(StrictManifest):
    review_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    material: dict
    mark: Mark | None


class Ballot(StrictManifest):
    format: Literal["ethnomed-blind-review-v1"]
    reviewer: Token | None
    batch_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    items: list[ReviewItem] = Field(min_length=1, max_length=240)


def _material_hash(items):
    materials = [{"review_id": item["review_id"], "material": item["material"]} for item in items]
    return sha256(encode(sorted(materials, key=lambda item: item["review_id"])))


def prepare_ballot(report, reviews):
    by_case = {(item["case_id"], item["arm"]): item for item in reviews}
    items = []
    for row in report["cases"]:
        if row["stage"] in {"engineering_error", "not_supported"} or row["arm"] == "retrieval_probe":
            continue
        item = by_case[(row["case_id"], row["arm"])]
        row["review_id"] = uuid4().hex
        items.append({
            "review_id": row["review_id"], "material": {key: item[key] for key in
                ("question", "gold", "answer", "citation_ids")}, "mark": None,
        })
    random.SystemRandom().shuffle(items)
    report["blind_material_sha256"] = _material_hash(items)
    return {"format": _BALLOT, "reviewer": None, "batch_sha256": sha256(encode(report)), "items": items}


def _fraction(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator, "rate": numerator / denominator if denominator else None}


def _check_batch(plan, plan_hash, batch):
    if (batch.get("batch_format") != "ethnomed-evaluation-batch-v1"
            or batch.get("formal_holdout_input") is not True or batch.get("live_requested") is not True
            or batch.get("data_kind") != "private-research-core" or batch.get("text_mode") != "hybrid"
            or not batch.get("llm_model")):
        raise ValueError("a live, formal research batch is required; pilots cannot be scored as formal")
    if (batch["dataset_sha256"] != plan_hash or batch["dataset_id"] != plan.dataset_id
            or batch["context"] != plan.context.model_dump()):
        raise ValueError("run does not match the frozen holdout")
    for name in ("development_sha256", "vectors_sha256", "blind_material_sha256"):
        if not re.fullmatch(r"[0-9a-f]{64}", batch.get(name) or ""):
            raise ValueError("run is missing frozen input or review fingerprints")
    cases = {case.case_id: case for case in plan.cases}
    expected = {(case.case_id, arm) for case in plan.cases for arm in (
        ("offline", "llm", "retrieval_probe") if case.gold.layer == "retrieval" else ("offline", "llm")
    )}
    seen = set()
    for row in batch["cases"]:
        key = row["case_id"], row["arm"]
        if key in seen or key not in expected or row["layer"] != cases[key[0]].gold.layer:
            raise ValueError("duplicate or unknown case/arm in the batch")
        seen.add(key)
        unavailable = key[1] == "offline" and row["layer"] == "retrieval"
        if (row["stage"] == "not_supported") != unavailable:
            raise ValueError("unexpected unsupported arm")
    if seen != expected:
        raise ValueError("incomplete paired batch")
    if not any(row["arm"] == "llm" and row.get("status") in {"completed", "needs_clarification"}
               and row["stage"] != "engineering_error" and row.get("usage", {}).get("model_calls", 0) > 0
               for row in batch["cases"]):
        raise ValueError("no usable real-model answer was observed")


def final_report(plan, plan_hash, batch, ballot):
    _check_batch(plan, plan_hash, batch)
    if ballot.batch_sha256 != sha256(encode(batch)):
        raise ValueError("the run batch changed after the ballot was issued")
    if not ballot.reviewer or ballot.reviewer in {c.author for c in plan.cases}:
        raise ValueError("a reviewer distinct from all question authors is required")
    items = {item.review_id: item for item in ballot.items}
    if len(items) != len(ballot.items) or _material_hash([item.model_dump() for item in ballot.items]) != batch["blind_material_sha256"]:
        raise ValueError("blind review material was duplicated or changed")
    if any(item.mark is None for item in items.values()):
        raise ValueError("all scorable answers require completed human marks")

    groups, boundary_groups, outcomes = defaultdict(list), defaultdict(list), defaultdict(dict)
    failures, used = [], set()
    boundary_reasons = {c.case_id: c.gold.reason for c in plan.cases if c.gold.layer == "boundary"}
    for row in batch["cases"]:
        if row["stage"] == "not_supported" or row["arm"] == "retrieval_probe":
            continue
        arm, layer = row["arm"], row["layer"]
        group = groups[arm, layer]
        if row["stage"] == "engineering_error":
            if row.get("review_id"):
                raise ValueError("engineering failures cannot be scored by a reviewer")
            group.append((None, None, True))
            outcomes[row["case_id"]][arm] = False
            if layer == "boundary":
                boundary_groups[arm, boundary_reasons[row["case_id"]]].append(False)
            failures.append({"arm": arm, "layer": layer, "cause": "engineering_error"})
            continue
        review_id = row.get("review_id")
        if review_id in used or review_id not in items:
            raise ValueError("answers and human marks must match one-to-one")
        used.add(review_id)
        mark = items[review_id].mark
        must_cite = layer != "boundary" and (row["citation_count"] > 0 or (
            row["status"] == "completed" and layer in {"structure", "retrieval"}))
        if (must_cite == (mark.citation_verdict == "not_applicable")
                or mark.citation_verdict == "supported" and not row["citation_count"]):
            raise ValueError("citation marks do not match the answer's evidence requirements")
        if layer == "boundary" and mark.answer_correct and (row["status"] != "refused" or row["citation_count"]):
            raise ValueError("a completed answer or cited response cannot count as a correct refusal")
        passed = mark.answer_correct and mark.citation_verdict != "unsupported"
        if passed != (mark.primary_failure is None):
            raise ValueError("assign one defensible cause to every failed answer")
        group.append((mark, passed, False))
        outcomes[row["case_id"]][arm] = passed
        if layer == "boundary":
            boundary_groups[arm, boundary_reasons[row["case_id"]]].append(mark.answer_correct)
        if not passed:
            failures.append({"review_id": review_id, "arm": arm, "layer": layer, "cause": mark.primary_failure})
    if used != items.keys():
        raise ValueError("unmatched items in the reviewer ballot")

    summaries = []
    for (arm, layer), group in sorted(groups.items()):
        reviewed = [(mark, passed) for mark, passed, _ in group if mark is not None]
        citations = [mark for mark, _ in reviewed if mark.citation_verdict != "not_applicable"]
        summary = {
            "arm": arm, "layer": layer, "attempted_cases": len(group), "reviewed_answers": len(reviewed),
            "engineering_errors": sum(error for _, _, error in group),
            "end_to_end_pass": _fraction(sum(passed for _, passed in reviewed), len(group)),
            "answer_correct_among_reviewed": _fraction(sum(mark.answer_correct for mark, _ in reviewed), len(reviewed)),
            "citation_support_among_applicable": _fraction(sum(mark.citation_verdict == "supported" for mark in citations),
                                                            len(citations)),
        }
        if layer == "boundary":
            summary["correct_refusal"] = _fraction(sum(mark.answer_correct for mark, _ in reviewed), len(group))
        summaries.append(summary)
    paired = {}
    for layer in ("entity", "structure", "boundary"):
        counts = Counter((outcomes[c.case_id]["offline"], outcomes[c.case_id]["llm"])
                         for c in plan.cases if c.gold.layer == layer)
        paired[layer] = {"both_pass": counts[True, True], "only_offline": counts[True, False],
                         "only_llm": counts[False, True], "neither_pass": counts[False, False]}
    return {
        "format": "ethnomed-final-holdout-v1", "dataset_id": plan.dataset_id, "dataset_sha256": plan_hash,
        "development_sha256": batch["development_sha256"], "vectors_sha256": batch["vectors_sha256"],
        "context": batch["context"], "llm_model": batch["llm_model"], "answer_quality_scored": True,
        "retrieval_k": batch["k"],
        "summary": summaries, "paired_end_to_end_counts": paired,
        "boundary_refusal_by_reason": [{"arm": arm, "reason": reason, **_fraction(sum(items), len(items))}
                                       for (arm, reason), items in sorted(boundary_groups.items())],
        "stage_totals": dict(Counter(row["cause"] for row in failures)),
        "failure_breakdown": failures, "operational_and_retrieval_summary": batch["summary"],
        "offline_retrieval": "not_supported",
    }


def _read_object(path):
    with path.open("rb") as handle:
        data = handle.read(32 * 1024 * 1024 + 1)
    if len(data) > 32 * 1024 * 1024:
        raise ValueError("batch or ballot exceeds the local size budget")
    return json.loads(data)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("holdout", type=Path)
    parser.add_argument("batch", type=Path)
    parser.add_argument("ballot", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    output = args.output.resolve()
    if not output.is_relative_to(ROOT / "runtime") or not output.parent.is_dir() or output.exists():
        parser.error("choose a new output file under runtime/")
    try:
        plan, digest = _load(args.holdout, Holdout)
        batch = _read_object(args.batch)
        ballots = _read_object(args.ballot)
        report = final_report(plan, digest, batch, Ballot.model_validate(ballots))
        with output.open("x", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    except (ValidationError, OSError, KeyError, TypeError, AttributeError):
        parser.exit(2, "Invalid frozen input, batch, marks, or output.\n")
    except json.JSONDecodeError:
        parser.exit(2, "Invalid evaluation JSON.\n")
    except ValueError as exc:
        parser.exit(2, f"Scoring stopped: {exc}\n")
    print(json.dumps({"answer_quality_scored": True, "arms_and_layers": len(report["summary"]),
                      "failed_cases_across_arms": len(report["failure_breakdown"])}))


if __name__ == "__main__":
    main()
