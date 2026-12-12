"""Verify reviewed PDF release and withdrawal on fresh, isolated local databases."""

import argparse
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import evidence, graph, publication
from app.audit import AuditStore
from app.config import ROOT
from app.docling_ingest import stage_pdf
from app.evidence_bundle import rows
from app.evidence_import import import_bundle as install_evidence
from app.graph_bundle import relation_id
from app.graph_import import import_bundle as install_core
from app.identity_bundle import import_bundle as install_identity
from app.relation_review import CandidateBatch, RelationReviewStore, ReviewDecision
from app.synthetic_relation_release import build
from scripts.synthetic_demo import generate

_SUBJECT = "H0000003"
_DUAL, _SOLE = "C0000001", "C0000002"
_A, _B = "pdf-demo-a", "pdf-demo-b"
_COMMON_A = "In synthetic fixture A, specimen gamma contained compound alpha."
_SOLE_A = "In synthetic fixture A, specimen gamma contained compound beta."
_COMMON_B = "In synthetic fixture B, specimen gamma contained compound alpha."


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _demo_url(raw, *, postgres=False):
    url = urlsplit(raw)
    scheme = ("postgresql", "postgres") if postgres else ("bolt",)
    blocked_ports = {5432} if postgres else {7687, 17687}
    if (url.scheme not in scheme or url.hostname != "127.0.0.1" or not url.port
            or url.port in blocked_ports or (not postgres and (url.path or url.query or url.fragment or url.username))):
        raise ValueError("configure an explicit loopback demo URL on a non-default port")
    return raw


def _pdf(path, texts):
    from reportlab.pdfgen.canvas import Canvas
    document = Canvas(str(path), invariant=True)
    for text in texts:
        document.drawString(60, 740, text)
        document.showPage()
    document.save()


def _batch(bundle, manifest, core_id, suggestions):
    candidates = []
    for text, compound in suggestions:
        matches = [row for row in rows(bundle, "chunks") if text in row["text"]]
        _require(len(matches) == 1, "fixture quote was not uniquely extracted")
        candidates.append(dict(chunk_id=matches[0]["id"], content_hash=matches[0]["content_hash"],
                               subject_id=_SUBJECT, predicate="CONTAINS", object_id=compound, quote=text))
    return CandidateBatch(bundle_id=manifest["bundle_id"], core_release_id=core_id, candidates=candidates)


def _decide(store, candidate, decision):
    review = ReviewDecision(decision=decision, candidate_sha256=candidate["candidate_sha256"],
                            revision=candidate["revision"], reviewer="synthetic-demo", reason="Synthetic fixture verification.")
    return store.decide(candidate["source_namespace"], candidate["candidate_id"], review)["candidate"]


def _install(folder):
    reports = [install_core(folder / "core", publish=True, activate=False),
               install_evidence(folder / "evidence", publish=True), install_identity(folder / "identity")]
    _require(all(result["passed"] for result in reports), "release fingerprint or linkage audit failed")
    return reports


def _read(context=None):
    projected = graph.read("compounds", context=context, herb_id=_SUBJECT, after="", limit=10)
    out = {}
    for compound in (_DUAL, _SOLE):
        rid = relation_id("herb_compound", dict(herb_id=_SUBJECT, compound_id=compound))
        matches = [row for row in projected["items"] if row["item"]["id"] == compound]
        citing = evidence.relation(rid, context=projected["read_context"])["items"]
        out[compound] = dict(edge_count=len(matches),
                             core_sources=sorted(matches[0]["sources"].split("|")) if matches else [],
                             evidence_sources=sorted(item["record"]["source"] for item in citing),
                             evidence_records=sorted(item["record"]["id"] for item in citing))
    return {"context": projected["read_context"], "edges": out}


def _edge(report, compound, namespaces):
    observed = report["edges"][compound]
    sources = sorted(f"pdf:{namespace}" for namespace in namespaces)
    _require(observed["edge_count"] == int(bool(sources)) and
             observed["core_sources"] == observed["evidence_sources"] == sources,
             "structural edge and attributed sources do not match")


def run(folder, store):
    with graph.session() as handle:
        _require(handle.run("MATCH (n) RETURN 1 AS occupied LIMIT 1").single() is None,
                 "the demo requires an empty isolated Neo4j database")
    folder.mkdir(exist_ok=False)
    baseline = folder / "baseline"
    baseline_id = generate(baseline)[0]["core_release_id"]
    accepted = {}
    for namespace, suggestions in ((_A, [(_COMMON_A, _DUAL), (_SOLE_A, _SOLE)]), (_B, [(_COMMON_B, _DUAL)])):
        path = folder / f"{namespace}.pdf"
        staging = folder / "staging"
        _pdf(path, [text for text, _ in suggestions])
        manifest = stage_pdf(path, staging, namespace=namespace, source_key="fixture")
        bundle = staging / manifest["directory"]
        batch = _batch(bundle, manifest, baseline_id, suggestions)
        staged_again = stage_pdf(path, staging, namespace=namespace, source_key="fixture")
        _require(staged_again == {**manifest, "reused": True}, "repeated PDF staging changed the bundle")
        items = store.submit(bundle, batch)["items"]
        replayed = store.submit(bundle, batch)["items"]
        _require(all(not item["reused"] for item in items) and
                 replayed == [{**item, "reused": True} for item in items], "candidate replay created duplicates")
        accepted[namespace] = [_decide(store, candidate, "accept") for candidate in items]

    v1_dir = folder / "published-v1"
    v1 = build(baseline / "v1", v1_dir, store.accepted_snapshot(baseline_id, [_A, _B]))
    original = _install(v1_dir)
    replay = _install(v1_dir)
    _require(all(result["already_imported"] for result in replay) and
             all(first["datasets"] == second["datasets"] for first, second in zip(original, replay)),
             "duplicate graph import changed counts or fingerprints")
    publication.switch(v1, reason="Synthetic PDF demo v1")
    before = _read()
    _edge(before, _DUAL, [_A, _B])
    _edge(before, _SOLE, [_A])
    bad = folder / "broken.pdf"
    bad.write_bytes(b"%PDF-1.7\nnot a PDF document")
    staged_before = sorted(p.name for p in staging.iterdir())
    try:
        stage_pdf(bad, staging, namespace=_A, source_key="broken")
    except ValueError as err:
        _require("convert" in str(err) or "conversion" in str(err), "expected genuine parser failure")
    else:
        raise ValueError("damaged file unexpectedly staged")
    _require(sorted(p.name for p in staging.iterdir()) == staged_before and _read() == before
             and len(store.accepted_snapshot(baseline_id, [_A, _B])) == 3,
             "parse failure changed staging, accepted candidates or the published graph")
    for candidate in accepted[_A]:
        _decide(store, candidate, "withdraw")
    _require(_read() == before, "audit withdrawal changed a published graph before release")

    v2_dir = folder / "published-v2"
    v2 = build(baseline / "v1", v2_dir, store.accepted_snapshot(baseline_id, [_A, _B]))
    _require(all(v1[key] != v2[key] for key in v1), "release IDs did not change")
    _install(v2_dir)
    _require(_read() == before, "installing v2 prematurely switched the active core")
    publication.switch(v2, reason="Synthetic PDF source A withdrawn")
    after = _read()
    _edge(after, _DUAL, [_B])
    _edge(after, _SOLE, [])
    _require(set(after["edges"][_DUAL]["evidence_records"]) < set(before["edges"][_DUAL]["evidence_records"]),
             "surviving source B citation changed identity")
    _require(_read(v1) == before and after["context"] == v2, "historical view changed")
    old_record = before["edges"][_SOLE]["evidence_records"][0]
    _require(evidence.record(old_record, v1["evidence_release_id"]) is not None and
             evidence.record(old_record, v2["evidence_release_id"]) is None, "withdrawn citation leaked across versions")
    report = dict(passed=True, data_mode="synthetic", checks=dict(
        duplicate_pdf_import=True, damaged_pdf_isolated=True, dual_support_after_withdrawal=True,
        sole_support_removed=True, historical_release_readable=True), v1=before, v2=after,
        duplicate_import_counts={dataset: {key: item["count"] for key, item in result["datasets"].items()}
                                 for dataset, result in zip(("core", "evidence", "identity"), replay)})
    (folder / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="new output directory inside local runtime/")
    args = parser.parse_args()
    directory = args.directory.resolve()
    if not directory.is_relative_to(ROOT / "runtime") or not directory.parent.is_dir() or directory.exists():
        parser.error("choose a new directory inside project runtime/")
    try:
        bolt = _demo_url(os.getenv("ETHNOMED_RELATION_DEMO_NEO4J_URI", ""))
        postgres = _demo_url(os.getenv("ETHNOMED_RELATION_DEMO_POSTGRES_URL", ""), postgres=True)
        password = os.getenv("ETHNOMED_RELATION_DEMO_NEO4J_PASSWORD")
        _require(password, "explicit demo Neo4j credentials are required")
        os.environ.update(NEO4J_URI=bolt, NEO4J_PASSWORD=password, NEO4J_USER="neo4j", NEO4J_DATABASE="neo4j")
        with redirect_stdout(sys.stderr):
            report = run(directory, RelationReviewStore(AuditStore(database_url=postgres)))
    finally:
        graph.close()
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
