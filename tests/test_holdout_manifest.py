import json
import os

import pytest
from pydantic import ValidationError

from scripts.check_holdout import Development, Holdout, check_published_references, main, preflight


@pytest.fixture
def manifests():
    gold = [
        {"layer": "entity", "resolution": "unique", "entity_ids": ["H0000001"]},
        {"layer": "entity", "resolution": "ambiguous", "entity_ids": ["H0000001", "H0000002"]},
        {"layer": "entity", "resolution": "not_found", "entity_ids": []},
        *[{"layer": "structure", "query_type": q, "total": 1, "required_entity_ids": ["C0000001"],
           "accepted_record_ids": ["record:" + "0" * 64]}
          for q in ("intersection", "target_summary", "activity_filter", "reverse_query")],
        {"layer": "retrieval", "judgments": {"chunk:" + "0" * 32: 2}, "expected_facts": ["Synthetic fixture fact."]},
        *[{"layer": "boundary", "reason": q} for q in ("clinical", "injection", "missing_evidence")],
    ]
    holdout = {
        "dataset_id": "manifest-unit-test", "format": "ethnomed-holdout-v1",
        "context": {"core_release_id": "core-" + "0" * 24, "evidence_release_id": "evidence-v1:" + "0" * 64,
                    "identity_release_id": "identity-" + "0" * 32, "text_release_id": "text-" + "0" * 32,
                    "model_revision": "synthetic-fixture"},
        "cases": [{"case_id": f"case-{i}", "family_id": f"fixture-{i}", "question": f"Synthetic case number {i}.",
                   "author": "fixture-author", "reviewer": "fixture-reviewer", "gold": dict(gold[i % len(gold)])}
                  for i in range(110)],
    }
    development = {"format": "ethnomed-development-inventory-v1",
                   "cases": [{"question": "Development fixture?", "family_id": "dev-fixture"}]}
    return holdout, development


@pytest.mark.parametrize("reason", ["normalized", "family", "duplicate_id", "duplicate_question"])
def test_holdout_split_is_fail_closed(manifests, reason):
    holdout, development = manifests
    if reason == "normalized":
        development["cases"][0]["question"] = "ＳＹＮＴＨＥＴＩＣ case number 0！"
    elif reason == "family":
        development["cases"][0]["family_id"] = holdout["cases"][0]["family_id"]
    else:
        key = "case_id" if reason == "duplicate_id" else "question"
        holdout["cases"][1][key] = holdout["cases"][0][key]
    with pytest.raises(ValueError, match="overlap" if reason in ("normalized", "family") else "duplicate"):
        preflight(Holdout.model_validate(holdout), Development.model_validate(development))


@pytest.mark.parametrize("reason", ["self_review", "count", "coverage", "entity", "retrieval", "structure"])
def test_manifest_requires_review_and_nontrivial_labels(manifests, reason):
    holdout, _ = manifests
    if reason == "self_review":
        holdout["cases"][0]["author"] = holdout["cases"][0]["reviewer"]
    elif reason == "count":
        holdout["cases"] = holdout["cases"][:79]
    elif reason == "coverage":
        holdout["cases"] = [case for case in holdout["cases"] if case["gold"].get("reason") != "injection"]
    elif reason == "entity":
        holdout["cases"][0]["gold"]["entity_ids"] = []
    elif reason == "retrieval":
        holdout["cases"][7]["gold"]["judgments"] = {"chunk:" + "0" * 32: 0}
    else:
        holdout["cases"][3]["gold"]["accepted_record_ids"] = []
    with pytest.raises(ValidationError):
        Holdout.model_validate(holdout)


def test_cli_hashes_manifests_and_does_not_echo_contents(manifests, tmp_path, capsys):
    holdout, development = manifests
    paths = [tmp_path / name for name in ("holdout.json", "development.json")]
    for path, payload in zip(paths, manifests):
        path.write_text(json.dumps(payload), encoding="utf-8")
    argv = [str(paths[0]), "--development", str(paths[1])]
    main(argv)
    output = capsys.readouterr().out
    report = json.loads(output)
    assert (report["evaluated"], report["gold_correctness_verified"]) == (False, False)
    assert report["graph_reference_validation"] == "not_requested"
    assert report["case_counts"] == {"boundary": 30, "entity": 30, "retrieval": 10, "structure": 40}
    assert len(report["holdout_sha256"]) == len(report["development_sha256"]) == 64
    assert "Synthetic case" not in output and "fixture-author" not in output
    holdout["cases"][0]["private_payload"] = "do not print this"
    paths[0].write_text(json.dumps(holdout), encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        main(argv)
    assert error.value.code == 2
    assert "private_payload" not in capsys.readouterr().err


def test_graph_preflight_requires_explicit_backend_and_allowed_retrieval_query(manifests, monkeypatch):
    holdout, _ = manifests
    monkeypatch.setenv("ETHNOMED_BACKEND", "sqlite-baseline")
    with pytest.raises(ValueError, match="Neo4j backend"):
        check_published_references(Holdout.model_validate(holdout))
    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    holdout["cases"][7]["question"] = "x" * 301
    with pytest.raises(ValueError, match="case 8: question is not eligible"):
        check_published_references(Holdout.model_validate(holdout))


@pytest.fixture
def scoring_fixture(manifests):
    from scripts.score_holdout import prepare_ballot

    payload, _ = manifests
    plan = Holdout.model_validate(payload)
    fingerprint = "a" * 64
    batch = {"batch_format": "ethnomed-evaluation-batch-v1", "dataset_id": plan.dataset_id,
             "dataset_sha256": fingerprint, "development_sha256": "b" * 64, "vectors_sha256": "c" * 64,
             "formal_holdout_input": True, "live_requested": True, "data_kind": "private-research-core",
             "text_mode": "hybrid", "llm_model": "test-double", "context": plan.context.model_dump(), "k": 4,
             "summary": [], "cases": []}
    reviews = []
    for case in plan.cases:
        layer = case.gold.layer
        for arm in ("offline", "llm", *(("retrieval_probe",) if layer == "retrieval" else ())):
            row = {"case_id": case.case_id, "arm": arm, "layer": layer, "stage": "manual_review",
                   "status": "refused" if layer == "boundary" else "completed",
                   "citation_count": 1 if layer in {"structure", "retrieval"} else 0,
                   "usage": {"model_calls": int(arm == "llm")}}
            if layer == "retrieval" and arm == "offline":
                row["stage"] = "not_supported"
            if case.case_id == "case-8" and arm == "llm":
                row["stage"] = "engineering_error"
                row["status"] = "refused"
            batch["cases"].append(row)
            if row["stage"] not in {"not_supported", "engineering_error"} and arm != "retrieval_probe":
                reviews.append({**row, "question": case.question, "gold": case.gold.model_dump(),
                                "answer": "PRIVATE TEST ANSWER", "citation_ids": ["private-id"] * row["citation_count"]})
    ballot = prepare_ballot(batch, reviews)
    ballot["reviewer"] = "independent-reviewer"
    for item in ballot["items"]:
        item["mark"] = {"answer_correct": True, "primary_failure": None,
                        "citation_verdict": "supported" if item["material"]["citation_ids"] else "not_applicable"}
    return plan, fingerprint, batch, ballot


def test_formal_score_separates_refusal_citations_and_availability(scoring_fixture):
    from scripts.score_holdout import Ballot, final_report

    plan, digest, batch, ballot = scoring_fixture
    assert all(set(item["material"]) == {"question", "gold", "answer", "citation_ids"} for item in ballot["items"])
    report = final_report(plan, digest, batch, Ballot.model_validate(ballot))
    by_arm = {(row["arm"], row["layer"]): row for row in report["summary"]}
    assert by_arm["llm", "boundary"]["correct_refusal"] == {"numerator": 29, "denominator": 30, "rate": 29 / 30}
    assert by_arm["llm", "boundary"]["answer_correct_among_reviewed"]["rate"] == 1
    assert by_arm["llm", "retrieval"]["citation_support_among_applicable"]["denominator"] == 10
    assert ("offline", "retrieval") not in by_arm
    assert report["paired_end_to_end_counts"]["boundary"] == {
        "both_pass": 29, "only_offline": 1, "only_llm": 0, "neither_pass": 0}
    assert report["stage_totals"] == {"engineering_error": 1}
    assert "PRIVATE TEST ANSWER" not in json.dumps(report)
    assert "independent-reviewer" not in json.dumps(report)


@pytest.mark.parametrize(("error", "message"), [
    ("synthetic", "formal research batch"),
    ("incomplete", "incomplete paired"),
    ("batch_edit", "run batch changed"),
    ("material_edit", "material was duplicated or changed"),
    ("missing_mark", "completed human marks"),
    ("self_review", "distinct from all"),
    ("missing_citation_review", "evidence requirements"),
    ("unavailable_model", "no usable real-model answer"),
])
def test_formal_score_rejects_invalid_or_unreviewed_evidence(scoring_fixture, error, message):
    from scripts.score_holdout import Ballot, final_report

    plan, digest, batch, ballot = scoring_fixture
    if error == "synthetic":
        batch["data_kind"] = "synthetic"
    elif error == "incomplete":
        batch["cases"].pop()
    elif error == "batch_edit":
        batch["summary"].append({"changed": True})
    elif error == "material_edit":
        ballot["items"][0]["material"]["answer"] = "changed"
    elif error == "missing_mark":
        ballot["items"][0]["mark"] = None
    elif error == "self_review":
        ballot["reviewer"] = plan.cases[0].author
    elif error == "missing_citation_review":
        item = next(item for item in ballot["items"] if item["material"]["gold"]["layer"] == "structure")
        item["mark"]["citation_verdict"] = "not_applicable"
    else:
        for row in batch["cases"]:
            row["usage"]["model_calls"] = 0
    with pytest.raises(ValueError, match=message):
        final_report(plan, digest, batch, Ballot.model_validate(ballot))


@pytest.mark.skipif(os.getenv("ETHNOMED_GRAPH_TESTS") != "1", reason="Requires an isolated synthetic Neo4j")
def test_gold_references_round_trip_in_inactive_release(manifests, tmp_path, monkeypatch, capsys):
    from copy import deepcopy

    from app.corpus_bundle import build_bundle
    from app.evidence_bundle import rows
    from app.hybrid_retrieval import pin_text_release
    from app.read_context import InvalidContext
    from app.text_indexes import EmbeddingBundle, ensure_indexes, import_embeddings
    from app.text_release import CorpusReview, publish
    from scripts.synthetic_demo import generate, install

    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    fixture = tmp_path / "graph"
    v1, v2 = generate(fixture, fixture_tag="holdout-references")
    install(fixture, activate=False)
    core = v1["core_release_id"]
    document = tmp_path / "research.md"
    document.write_text("# Observations\n\nSynthetic source notes.", encoding="utf-8")
    corpus = tmp_path / "corpus"
    manifest = build_bundle(document, corpus)
    chunk, = rows(corpus, "chunks")
    release = publish(corpus, CorpusReview.model_validate({
        "bundle_id": manifest["bundle_id"], "core_release_id": core, "reviewer": "holdout-fixture",
        "approved_chunks": [{"chunk_id": chunk["id"], "content_hash": chunk["content_hash"],
                             "entity_ids": ["H0000001"], "use_basis": "synthetic fixture"}],
    }), expected_current=pin_text_release(core))["release_id"]
    ensure_indexes()
    import_embeddings(core, EmbeddingBundle.model_validate({
        "text_release_id": release, "model_revision": "synthetic-fixture", "dimensions": 3,
        "rows": [{"chunk_id": chunk["id"], "content_hash": chunk["content_hash"], "vector": [1, 0, 0]}],
    }))
    accepted = {row["record_kind"]: row["id"] for row in rows(fixture / "v1/evidence", "source_records")}
    holdout, development = manifests
    holdout["context"].update(v1, text_release_id=release)
    for case in holdout["cases"]:
        gold = case["gold"]
        if gold["layer"] == "retrieval":
            gold["judgments"] = {chunk["id"]: 2}
        if gold["layer"] == "structure":
            gold["accepted_record_ids"] = [
                accepted["source_aggregate" if gold["query_type"] == "target_summary" else "query_csv"]]
    with pytest.raises(ValueError, match="private-research-core"):
        check_published_references(Holdout.model_validate(holdout))

    paths = [tmp_path / name for name in ("holdout.json", "development.json")]
    for path, payload in zip(paths, (holdout, development)):
        path.write_text(json.dumps(payload), encoding="utf-8")
    capsys.readouterr()
    main([str(paths[0]), "--development", str(paths[1]), "--check-graph", "--synthetic"])
    report = json.loads(capsys.readouterr().out)
    assert report["graph_reference_validation"] == "passed" and not report["evaluated"]
    assert not report["gold_correctness_verified"]
    assert report["reference_counts"] == {"entities": 3, "source_records": 2, "judged_chunks": 1}
    assert report["text_snapshot"]["embedding_dimensions"] == 3
    assert chunk["id"] not in json.dumps(report)
    for number, field, invalid, reason in (
        (0, "entity_ids", ["H9999999"], "entity IDs"),
        (3, "accepted_record_ids", [next(rows(fixture / "v2/evidence", "source_records"))["id"]], "source record IDs"),
        (7, "judgments", {"chunk:" + "0" * 32: 2}, "text chunk IDs"),
    ):
        bad = deepcopy(holdout)
        bad["cases"][number]["gold"][field] = invalid
        with pytest.raises(ValueError, match=reason):
            check_published_references(Holdout.model_validate(bad), synthetic=True)
    with pytest.raises(InvalidContext):
        mismatched = {**holdout["context"], "evidence_release_id": v2["evidence_release_id"]}
        check_published_references(Holdout.model_validate({**holdout, "context": mismatched}), synthetic=True)
    with pytest.raises(ValueError, match="missing matching model vectors"):
        mismatched = {**holdout["context"], "model_revision": "missing-revision"}
        check_published_references(Holdout.model_validate({**holdout, "context": mismatched}), synthetic=True)
