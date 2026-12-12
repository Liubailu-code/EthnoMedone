"""Safety/regression checks for the core graph migration, with optional live DB tests."""
import json
import os
import sqlite3
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from app import graph
from app.graph_bundle import build_bundle, file_hash, load_manifest, relation_id
from app.main import app


@pytest.fixture
def bundle(tmp_path):
    source = tmp_path / "source.sqlite"
    with sqlite3.connect(source) as db:
        db.executescript("""
        CREATE TABLE herbs(herb_id TEXT PRIMARY KEY,cn_name,latin_name,pinyin,family,family_cn,herb_key);
        CREATE TABLE compounds(compound_id TEXT PRIMARY KEY,preferred_name,inchikey,evidence_level,source_dbs,canonical_smiles,molecular_formula,molecular_weight);
        CREATE TABLE targets(target_id TEXT PRIMARY KEY,preferred_name,gene_symbol,uniprot_id,organism,evidence_level);
        CREATE TABLE herb_compound(herb_id,compound_id,source_dbs,matched_latin,via_synonym,n_sources);
        CREATE TABLE compound_target(compound_id,target_id,source_db,activity_type,activity_relation,activity_value,activity_unit,reference,standard_value_nM,pchembl_value);
        INSERT INTO herbs VALUES('H0000001','黄芩','scutellaria',NULL,NULL,NULL,'synthetic-1');
        INSERT INTO herbs VALUES('H0000002','黄连','coptis',NULL,NULL,NULL,'synthetic-2');
        INSERT INTO compounds VALUES('C0000001','synthetic compound','TEST','A','TEST',NULL,NULL,NULL);
        INSERT INTO targets VALUES('T0000001','synthetic target','TEST',NULL,'synthetic species','B');
        INSERT INTO targets VALUES('T0000002','unreferenced target','EXCLUDED',NULL,'synthetic species','B');
        INSERT INTO herb_compound VALUES('H0000001','C0000001','TEST','scutellaria',0,1);
        INSERT INTO herb_compound VALUES('H0000002','C0000001','TEST','coptis',0,1);
        INSERT INTO compound_target VALUES('C0000001','T0000001','TEST','IC50','<',20.0,'nM','synthetic',20.0,NULL);
        """)
    output = tmp_path / "bundle"
    before = file_hash(source)
    manifest = build_bundle(source, output, synthetic=True)
    assert before == file_hash(source)
    return source, output, manifest


def test_export_preserves_ids_and_activity_and_rejects_overwrite(bundle):
    source, output, manifest = bundle
    assert manifest["files"]["targets"]["count"] == 1
    target = json.loads((output / "targets.jsonl").read_text())
    assert target["id"] == "T0000001"
    ct = json.loads((output / "compound_target.jsonl").read_text())
    assert (ct["activity_relation"], ct["activity_value"], ct["activity_unit"]) == ("<", 20.0, "nM")
    assert manifest["comparison_cases"][0]["compound_ids"] == ["C0000001"]
    assert load_manifest(output) == manifest
    with pytest.raises(FileExistsError):
        build_bundle(source, output, synthetic=True)


def test_real_export_rejects_unaudited_source(bundle, tmp_path):
    source, _, _ = bundle
    with pytest.raises(ValueError, match="configured source"):
        build_bundle(source, tmp_path / "other")


def test_bundle_tamper_is_detected(bundle):
    _, output, _ = bundle
    with (output / "targets.jsonl").open("a") as stream:
        stream.write("{}\n")
    with pytest.raises(ValueError, match="hash mismatch"):
        load_manifest(output)


def test_orphans_never_produce_completion_marker(bundle, tmp_path):
    source, _, _ = bundle
    with sqlite3.connect(source) as db:
        db.execute("INSERT INTO herb_compound VALUES('missing','C0000001','TEST','test',0,1)")
    output = tmp_path / "bad"
    with pytest.raises(ValueError, match="Orphan"):
        build_bundle(source, output, synthetic=True)
    assert not (output / "manifest.json").exists()


def test_relation_identity_uses_source_namespace_and_preserves_null():
    row = {"compound_id": "C0000001", "target_id": "T0000001", "source": "A", "activity_type": None}
    assert relation_id("compound_target", row) != relation_id("compound_target", {**row, "source": "B"})
    assert relation_id("compound_target", row) != relation_id("compound_target", {**row, "activity_type": ""})
    assert relation_id("compound_target", row) == relation_id("compound_target", {**row, "activity_value": 99})


def test_query_whitelist_and_budget_before_database():
    with pytest.raises(ValueError, match="allowlisted"):
        graph.read("MATCH (n) DETACH DELETE n")
    with pytest.raises(ValueError, match="limit"):
        graph.read("search", query="x", limit=101)


def test_graph_unconfigured_is_explicit_503(monkeypatch):
    monkeypatch.delenv("NEO4J_PASSWORD", raising=False)
    with TestClient(app) as client:
        assert client.get("/api/graph/status").status_code == 503
        assert client.get("/api/graph/herbs").status_code == 503
        assert client.get("/api/graph/herbs", params={"limit": 101}).status_code == 422
        assert client.get("/api/graph/compare", params={"first_id": "H0000001", "second_id": "H0000001"}).status_code == 422


def test_read_pins_release_and_binds_untrusted_names(monkeypatch):
    calls = []
    class Result(list):
        def single(self):
            return self[0] if self else None
    class Tx:
        def run(self, statement, parameters=None, **kwargs):
            calls.append((statement, parameters or kwargs))
            return Result([{"item": {"id":"test-release"}}]) if len(calls) == 1 else Result()
    class Session:
        def execute_read(self, fn):
            return fn(Tx())
    @contextmanager
    def session():
        yield Session()
    monkeypatch.setattr(graph, "session", session)
    name = "黄芩' MATCH (n) DETACH DELETE n //"
    result = graph.read("search", query=name, limit=5)
    assert result["release_id"] == "test-release"
    assert name not in calls[-1][0]
    assert calls[-1][1] == {"release_id":"test-release","query":name,"limit":6,"after":"","source":""}


@pytest.mark.skipif(os.getenv("ETHNOMED_GRAPH_TESTS") != "1", reason="Requires explicitly enabled local Neo4j")
def test_live_import_repeat_audit_and_failed_release_isolation(bundle):
    from app.graph_import import audit, import_bundle
    _, output, manifest = bundle
    with graph.session() as handle:
        before = handle.execute_read(lambda tx: [r.data() for r in tx.run("MATCH (s:GraphState {id:'current'}) RETURN s.release_id AS id")])
    first = import_bundle(output)
    second = import_bundle(output)
    assert first["passed"] and second["passed"]
    assert audit(manifest)["passed"]
    # Simulate a damaged staging projection. A failed audit cannot change current.
    with graph.session() as handle:
        handle.execute_write(lambda tx: tx.run("MATCH (n:Compound {release_id:$id}) SET n.name='corrupted staging fixture'", id=manifest["release_id"]).consume())
    assert not audit(manifest)["passed"]
    with graph.session() as handle:
        after = handle.execute_read(lambda tx: [r.data() for r in tx.run("MATCH (s:GraphState {id:'current'}) RETURN s.release_id AS id")])
    assert after == before
    # Retrying the same immutable input repairs staging; it is still not published.
    assert import_bundle(output)["passed"]
    malformed = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    malformed["files"]["herbs"]["count"] += 1
    (output / "manifest.json").write_text(json.dumps(malformed), encoding="utf-8")
    with pytest.raises(ValueError, match="Graph audit failed"):
        import_bundle(output, publish=True)
    with graph.session() as handle:
        still_current = handle.execute_read(lambda tx: [r.data() for r in tx.run("MATCH (s:GraphState {id:'current'}) RETURN s.release_id AS id")])
    assert still_current == before
