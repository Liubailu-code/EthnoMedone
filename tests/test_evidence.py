import json
import os
import sqlite3

import pytest

from app import graph
from app.evidence_bundle import build, load, rows
from app.graph_bundle import build_bundle, file_hash
from test_graph import bundle  # Reuse the explicitly synthetic core fixture.


@pytest.fixture
def evidence_bundle(bundle, tmp_path):
    source, _, _ = bundle
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE sources(source_code,source_name,version,url,license)")
        db.execute("INSERT INTO sources VALUES('TEST','Synthetic source','fixture','https://example.invalid','synthetic only')")
    core = tmp_path / "core-with-catalog"
    build_bundle(source, core, synthetic=True)
    ledger = tmp_path / "ledger.sqlite"
    with sqlite3.connect(ledger) as db:
        db.executescript("""
        CREATE TABLE metadata(key,value);
        INSERT INTO metadata VALUES('version','synthetic-fixture');
        CREATE TABLE files(id,path,sha256);
        INSERT INTO files VALUES(1,'synthetic-query.csv','fixture-hash');
        CREATE TABLE records(file_id,csv_record,end_line,herb_id,compound_id,source,source_comp_id,
            query_name,matched_name,matching,reference,evidence,status);
        INSERT INTO records VALUES(1,1,2,'H0000001','C0000001','TEST','external-1','query','matched','test-rule','ref','raw label','accepted');
        INSERT INTO records VALUES(1,2,3,'H0000001','C0000001','TEST','external-2','query','matched','test-rule','ref','raw label','accepted');
        INSERT INTO records VALUES(1,3,4,'H0000002','C0000001','TEST','external-1','query','matched','test-rule','ref','raw label','accepted');
        INSERT INTO records VALUES(1,4,5,'missing','wrong','TEST','external-3','query','wrong','test-rule','ref','raw label','quarantined');
        """)
    output = tmp_path / "evidence"
    before = file_hash(ledger)
    manifest = build(core, source, ledger, output, synthetic=True)
    assert file_hash(ledger) == before
    return core, source, ledger, output, manifest


def test_representative_policy_and_scientific_status(evidence_bundle):
    _, _, _, output, manifest = evidence_bundle
    assert manifest["ledger_audit"] == dict(accepted_rows=3, representative_records=2,
        represented_rows=3, covered_hc=2, quarantined_rows=1)
    records = list(rows(output, "source_records"))
    assert len(records) == 3 and all(r.get("csv_record") != 4 for r in records)
    assert records[0]["source_record_count"] == 2
    assert records[0]["csv_record"] == 1
    assert records[-1]["record_kind"] == "source_aggregate"
    observation = list(rows(output, "observations"))[0]
    assert (observation["activity_relation"], observation["activity_value"], observation["activity_unit"]) == ("<", 20.0, "nM")
    assert observation["measurement_granularity"] == "source_aggregate"
    assert all(r["scientific_review_status"] == "not_reviewed" for r in rows(output, "hc_assertions"))
    assert load(output) == manifest


def test_missing_accepted_provenance_blocks_bundle(evidence_bundle, tmp_path):
    core, source, ledger, _, _ = evidence_bundle
    with sqlite3.connect(ledger) as db:
        db.execute("DELETE FROM records WHERE herb_id='H0000002'")
    output = tmp_path / "incomplete"
    with pytest.raises(ValueError, match="coverage"):
        build(core, source, ledger, output, synthetic=True)
    assert not (output / "manifest.json").exists()


def test_ledger_version_and_source_hash_must_match(evidence_bundle, tmp_path):
    core, source, ledger, _, _ = evidence_bundle
    with sqlite3.connect(ledger) as db:
        db.execute("UPDATE metadata SET value='legacy-release'")
    with pytest.raises(ValueError, match="version mismatch"):
        build(core, source, ledger, tmp_path / "wrong-ledger", synthetic=True)
    with sqlite3.connect(source) as db:
        db.execute("UPDATE herbs SET cn_name='changed'")
    with pytest.raises(ValueError, match="snapshot differ"):
        build(core, source, ledger, tmp_path / "wrong-source", synthetic=True)


def test_evidence_hash_tamper(evidence_bundle):
    _, _, _, output, _ = evidence_bundle
    with (output / "source_records.jsonl").open("a") as stream:
        stream.write("{}\n")
    with pytest.raises(ValueError, match="hash mismatch"):
        load(output)


@pytest.mark.skipif(os.getenv("ETHNOMED_GRAPH_TESTS") != "1", reason="Explicit local Neo4j required")
def test_live_evidence_repeat_failed_publish_and_link_audit(evidence_bundle):
    from app.evidence_import import import_bundle, audit, WRITES
    from app.graph_import import import_bundle as import_core
    core, _, _, output, manifest = evidence_bundle
    core_id = manifest["core_release_id"]
    import_core(core)
    with graph.session() as handle:
        handle.execute_write(lambda tx: tx.run("MATCH (s:Snapshot {id:$id}) SET s.status='published'", id=core_id).consume())
        # Recover this disposable fixture if a previous test was interrupted after fault injection.
        for kind in ("hc_assertions", "ct_assertions"):
            handle.execute_write(lambda tx, dataset: tx.run(WRITES[dataset], {
                "release_id": manifest["release_id"], "core_release_id": core_id,
                "rows": list(rows(output, dataset))}).consume(), kind)
        before = handle.execute_read(lambda tx: tx.run("MATCH (s:EvidenceState {id:$id}) RETURN s.release_id AS id", id=core_id).single())
    assert import_bundle(output)["passed"]
    assert import_bundle(output)["passed"]
    bad_manifest = json.loads((output / "manifest.json").read_text())
    bad_manifest["files"]["source_records"]["count"] += 1
    (output / "manifest.json").write_text(json.dumps(bad_manifest))
    with pytest.raises(ValueError, match="Evidence audit failed"):
        import_bundle(output, publish=True)
    with graph.session() as handle:
        after = handle.execute_read(lambda tx: tx.run("MATCH (s:EvidenceState {id:$id}) RETURN s.release_id AS id", id=core_id).single())
        assert before == after
    (output / "manifest.json").write_text(json.dumps(manifest))
    assert import_bundle(output, publish=True)["passed"]
    from app.evidence import relation, record
    ct = next(rows(output, "ct_assertions"))
    result = relation(ct["id"], core_release_id=core_id)
    assert result["release_id"] == manifest["release_id"]
    evidence_record = result["items"][0]
    assert evidence_record["observation"]["activity_relation"] == "<"
    assert evidence_record["assertion"]["scientific_review_status"] == "not_reviewed"
    reread = record(evidence_record["record"]["id"], result["release_id"])
    assert reread["record"] == evidence_record["record"]
    assert reread["observation"] == evidence_record["observation"]
    assert record(evidence_record["record"]["id"], core_id) is None
    assert record("' MATCH (n) DETACH DELETE n //", result["release_id"]) is None
    # Corrupt only a link; node property fingerprints alone would miss this.
    with graph.session() as handle:
        handle.execute_write(lambda tx: tx.run("""MATCH (a:Assertion {release_id:$id})-[r:SUBJECT]->()
            WITH r LIMIT 1 DELETE r""", id=manifest["release_id"]).consume())
        assert not handle.execute_read(audit, manifest)["passed"]
        for kind in ("hc_assertions", "ct_assertions"):
            handle.execute_write(lambda tx, dataset: tx.run(WRITES[dataset], {
                "release_id": manifest["release_id"], "core_release_id": core_id,
                "rows": list(rows(output, dataset))}).consume(), kind)
        assert handle.execute_read(audit, manifest)["passed"]


@pytest.mark.parametrize("kind,locator", [
    ("query_csv", "42"), ("source_aggregate", "aggregate"),
    ("reviewed_pdf_candidate", "p:1/item:1"), ("unrecognized", "unknown"),
])
def test_record_kind_determines_citation_locator(kind, locator):
    from app import service

    record = {"id": "record", "source_path": "sample", "record_kind": kind}
    if kind == "query_csv":
        record["csv_record"] = 42
    if kind == "reviewed_pdf_candidate":
        record.update(source_locator=locator, import_status="accepted_candidate")
    row = {"record": record, "assertion": {"scientific_review_status": "not_reviewed"},
           "subject_id": "H0000001", "object_id": "C0000001"}
    document = service.source_document(row, "test-release")
    assert document["source_locator"] == f"sample #{locator}"
    assert document["source_version"] == "test-release"
    if kind == "reviewed_pdf_candidate":
        assert all(value in document["text"] for value in ("PDF", locator, "accepted_candidate", "not_reviewed"))
    if kind != "source_aggregate":
        assert "聚合记录" not in document["text"]
