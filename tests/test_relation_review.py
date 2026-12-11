import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app import docling_ingest
from app.audit import AuditConflict, AuditUnavailable
from app.corpus import encode, sha256
from app.relation_review import CandidateBatch, RelationReviewStore, ReviewDecision, prepare_candidates
from scripts import review_pdf_relations as cli

_QUOTE = "Specimen alpha contained compound beta."
_CORE = "core-" + "1" * 24


@pytest.fixture
def staged(tmp_path, monkeypatch):
    def item(text, page):
        return SimpleNamespace(label=SimpleNamespace(value="text"), text=text, prov=[SimpleNamespace(page_no=page)])

    monkeypatch.setattr(docling_ingest, "_convert", lambda *_: SimpleNamespace(
        iterate_items=lambda: iter([(item(_QUOTE + " An additional observation.", 1), 0),
                                    (item("Dosage: prohibited text.", 2), 0)])))
    source = tmp_path / "fixture.pdf"
    source.write_bytes(b"%PDF-1.7 mocked fixture")
    staging = tmp_path / "data/ingest-staging/pdf"

    def build(namespace="source-a"):
        manifest = docling_ingest.stage_pdf(source, staging, namespace=namespace, source_key="fixture")
        folder = staging / manifest["directory"]
        eligible = json.loads((folder / "chunks.jsonl").read_bytes())
        restricted = json.loads((folder / "restricted_chunks.jsonl").read_bytes())
        return folder, {"bundle_id": manifest["bundle_id"], "core_release_id": _CORE, "candidates": [{
            "chunk_id": eligible["id"], "content_hash": eligible["content_hash"], "subject_id": "H0000001",
            "predicate": "CONTAINS", "object_id": "C0000001", "quote": _QUOTE,
        }]}, restricted

    return build


def test_verified_binding_uses_source_location_and_never_saves_quote(staged):
    folder, batch, _ = staged()
    namespace, candidates = prepare_candidates(folder, CandidateBatch.model_validate(batch))
    assert namespace == "source-a"
    candidate_id, = candidates
    evidence = candidates[candidate_id]
    assert evidence["source_name"] == "source-a/fixture.pdf"
    assert evidence["source_locator"] == "p:1/item:1"
    assert evidence["quote_sha256"] == sha256(_QUOTE.encode())
    assert (evidence["quote_start"], evidence["quote_end"]) == (0, len(_QUOTE))
    assert _QUOTE not in json.dumps(evidence)
    assert prepare_candidates(folder, CandidateBatch.model_validate(batch))[1] == candidates
    batch["core_release_id"] = "core-" + "2" * 24
    assert candidate_id not in prepare_candidates(folder, CandidateBatch.model_validate(batch))[1]


@pytest.mark.parametrize(("field", "value"), [
    ("predicate", "TREATS"), ("subject_id", "C0000001"), ("object_id", "T0000001"),
])
def test_rejects_unknown_predicate_and_endpoint_types(staged, field, value):
    _, batch, _ = staged()
    batch["candidates"][0][field] = value
    with pytest.raises(ValidationError):
        CandidateBatch.model_validate(batch)


def test_rejects_changed_bundle_hash_quote_and_restricted_chunks(staged):
    folder, batch, restricted = staged()
    item, = batch["candidates"]

    def prepare(**changes):
        return prepare_candidates(folder, CandidateBatch.model_validate({**batch, **changes}))

    with pytest.raises(ValueError, match="does not match this staging bundle"):
        prepare(bundle_id="corpus:" + "0" * 32)
    with pytest.raises(ValueError, match="content hash"):
        prepare(candidates=[{**item, "content_hash": "0" * 64}])
    with pytest.raises(ValueError, match="verbatim"):
        prepare(candidates=[{**item, "quote": "This is not in the PDF."}])
    with pytest.raises(ValueError, match="research partition"):
        prepare(candidates=[{**item, "chunk_id": restricted["id"], "content_hash": restricted["content_hash"],
                             "quote": restricted["text"]}])
    with pytest.raises(ValueError, match="duplicate"):
        prepare(candidates=[item, item])
    path = folder / "chunks.jsonl"
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError):
        prepare()


def test_cli_fails_closed_without_postgres_and_outside_staging(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "must-not-create.sqlite"
    monkeypatch.delenv("ETHNOMED_AUDIT_DATABASE_URL", raising=False)
    monkeypatch.setenv("ETHNOMED_AUDIT_DB", str(db_path))
    with pytest.raises(SystemExit) as missing:
        cli.main(["list", "source-a"])
    assert missing.value.code == 1 and "requires ETHNOMED_AUDIT_DATABASE_URL" in capsys.readouterr().err
    assert not db_path.exists()
    with pytest.raises(SystemExit):
        cli.main(["submit", "../other", "unused.json"])
    assert "staging directory ID" in capsys.readouterr().err


def _postgres(store_factory):
    audit = store_factory()
    if audit.backend != "postgresql":
        with pytest.raises(AuditUnavailable):
            RelationReviewStore(audit)
        pytest.skip("relation candidates use PostgreSQL only")
    return audit


def _decision(candidate, decision, **changes):
    return ReviewDecision.model_validate({
        "decision": decision, "candidate_sha256": candidate["candidate_sha256"], "revision": candidate["revision"],
        "reviewer": "operator-1", "reason": "Checked wording against the PDF page.", **changes,
    })


def test_cli_review_history_and_namespace_isolation(store_factory, staged, tmp_path, monkeypatch, capsys):
    audit = _postgres(store_factory)
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setenv("ETHNOMED_AUDIT_DATABASE_URL", audit._database_url)

    def run(*args):
        cli.main(list(args))
        return json.loads(capsys.readouterr().out)

    for namespace in ("source-a", "source-b"):
        folder, batch, _ = staged(namespace)
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(batch), encoding="utf-8")
        submitted, = run("submit", folder.name, str(batch_path))["items"]
        assert not submitted["reused"]
        assert run("submit", folder.name, str(batch_path))["items"] == [{**submitted, "reused": True}]
        assert run("list", namespace)["items"][0]["status"] == "pending"

    a, = run("list", "source-a")["items"]
    b, = run("list", "source-b")["items"]
    assert a["candidate_id"] != b["candidate_id"]
    with pytest.raises(SystemExit):
        run("inspect", "source-b", a["candidate_id"])
    assert "not found" in capsys.readouterr().err

    def decide(candidate, decision):
        return run("decide", candidate["source_namespace"], candidate["candidate_id"], decision,
                   "--candidate-sha256", candidate["candidate_sha256"], "--revision", str(candidate["revision"]),
                   "--reviewer", "operator-1", "--reason", "Checked the cited source page.")

    accepted = decide(a, "accept")["candidate"]
    store = RelationReviewStore(audit)
    snapshot = store.accepted_snapshot(_CORE, ["source-a", "source-b"])
    assert [item["candidate_id"] for item in snapshot] == [a["candidate_id"]]
    assert store.accepted_snapshot("core-" + "f" * 24, ["source-a"]) == []
    assert run("list", "source-a")["items"] == []
    assert run("list", "source-a", "--status", "accepted")["items"] == [accepted]
    assert decide(accepted, "withdraw")["candidate"]["status"] == "withdrawn"
    assert decide(b, "reject")["candidate"]["status"] == "rejected"
    assert store.accepted_snapshot(_CORE, ["source-a", "source-b"]) == []
    history = run("inspect", "source-a", a["candidate_id"])
    assert [event["decision"] for event in history["events"]] == ["accept", "withdraw"]
    for revision, event in enumerate(history["events"], 1):
        assert event["revision"] == revision and event["core_release_id"] == _CORE
        assert event["content_hash"] == a["evidence"]["content_hash"]
        assert event["candidate_sha256"] == a["candidate_sha256"]
        assert event["reviewer"] == "operator-1" and event["reason"] == "Checked the cited source page."


def test_postgres_review_conflict_and_transaction_rollback(store_factory, staged, monkeypatch):
    audit = _postgres(store_factory)
    store = RelationReviewStore(audit)
    folder, batch, _ = staged()
    item, = batch["candidates"]
    batch["candidates"].append({**item, "object_id": "C0000002"})
    result = store.submit(folder, CandidateBatch.model_validate(batch))
    first, second = result["items"]
    page = store.list("source-a", limit=1)
    assert page["next_after"] == first["candidate_id"]
    assert store.list("source-a", after=page["next_after"], limit=1)["items"][0]["candidate_id"] == second["candidate_id"]
    namespace, identifier = "source-a", first["candidate_id"]
    with pytest.raises(AuditConflict, match="immutable"):
        changed = [{**entry, "quote": "An additional observation."} for entry in batch["candidates"]]
        store.submit(folder, CandidateBatch.model_validate({**batch, "candidates": changed}))
    with pytest.raises(AuditConflict):
        store.decide(namespace, identifier, _decision(first, "withdraw"))
    with pytest.raises(AuditConflict):
        store.decide(namespace, identifier, _decision(first, "accept", candidate_sha256="0" * 64))

    execute = audit._execute

    def inject(db, sql, params=()):
        if "INSERT INTO review_events" in sql:
            raise RuntimeError("injected event insert failure")
        return execute(db, sql, params)

    with monkeypatch.context() as patch:
        patch.setattr(audit, "_execute", inject)
        with pytest.raises(RuntimeError, match="injected"):
            store.decide(namespace, identifier, _decision(first, "accept"))
    assert store.inspect(namespace, identifier)["candidate"]["status"] == "pending"
    assert store.inspect(namespace, identifier)["events"] == []
    ready = Barrier(2, timeout=10)

    def contender(decision):
        other = RelationReviewStore(store_factory())
        ready.wait()
        try:
            return other.decide(namespace, identifier, _decision(first, decision))["event"]["decision"]
        except AuditConflict:
            return "conflict"

    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(contender, ("accept", "reject")))
    assert outcomes.count("conflict") == 1
    events = store.inspect(namespace, identifier)["events"]
    assert [event["decision"] for event in events] == [outcome for outcome in outcomes if outcome != "conflict"]
    with pytest.raises(AuditConflict):
        store.decide(namespace, identifier, _decision(first, "accept"))


def test_synthetic_release_keeps_baseline_support_and_pins_candidate_endpoints(staged, tmp_path):
    from app.evidence_bundle import rows
    from app.graph_bundle import file_hash
    from app.synthetic_relation_release import build
    from scripts.synthetic_demo import generate

    baseline = tmp_path / "baseline"
    version = generate(baseline)[0]
    base = baseline / "v1"
    base_edge_data = base / "core/herb_compound.jsonl"
    base_digest = file_hash(base_edge_data)
    folder, batch, _ = staged()
    batch["core_release_id"] = version["core_release_id"]

    def candidates(manual):
        source, prepared = prepare_candidates(folder, CandidateBatch.model_validate(manual))
        return [dict(source_namespace=source, candidate_id=identifier, evidence=ev,
                     candidate_sha256=sha256(encode([version["core_release_id"], ev])),
                     core_release_id=version["core_release_id"]) for identifier, ev in prepared.items()]

    accepted = candidates(batch)
    first = tmp_path / "first"
    duplicate = tmp_path / "duplicate"
    newer = tmp_path / "newer"
    first_version = build(base, first, accepted)
    assert build(base, duplicate, accepted) == first_version
    assert file_hash(first / "projection.json") == file_hash(duplicate / "projection.json")
    assert file_hash(first / "projection.json")[:24] == first_version["core_release_id"].removeprefix("core-")
    assert build(base, newer, []) != first_version

    def projection(root):
        return {(item["herb_id"], item["compound_id"]): item for item in rows(root / "core", "herb_compound")}

    assert projection(first)[("H0000001", "C0000001")]["sources"] == "TEST|pdf:source-a"
    assert projection(newer) == projection(base)
    assert file_hash(base_edge_data) == base_digest
    record, = [item for item in rows(first / "evidence", "source_records") if item["source"] == "pdf:source-a"]
    assert record["quote_sha256"] == sha256(_QUOTE.encode())
    assert _QUOTE not in json.dumps(record)
    batch["candidates"][0]["object_id"] = "C9999999"
    with pytest.raises(ValueError, match="synthetic baseline endpoints"):
        build(base, tmp_path / "invalid", candidates(batch))
    assert not (tmp_path / "invalid").exists()


@pytest.mark.parametrize(("url", "postgres"), [
    ("bolt://192.0.2.5:19729", False), ("bolt://127.0.0.1:17687", False),
    ("neo4j://127.0.0.1:19729", False), ("postgresql://127.0.0.1:5432/test", True),
])
def test_release_demo_rejects_shared_or_remote_databases(url, postgres):
    from scripts.verify_pdf_relation_release import _demo_url

    with pytest.raises(ValueError, match="loopback demo URL"):
        _demo_url(url, postgres=postgres)



def test_review_http_uses_authenticated_identity_and_rejects_stale_revision(store_factory, staged, monkeypatch):
    from contextlib import closing
    from fastapi.testclient import TestClient
    from app.main import app

    with closing(_postgres(store_factory)) as audit:
        folder, batch, _ = staged()
        reviews = RelationReviewStore(audit)
        reviews.submit(folder, CandidateBatch.model_validate(batch))
        monkeypatch.setattr(app.state, "audit_store", audit, raising=False)
        monkeypatch.setenv("ETHNOMED_OPERATOR_TOKEN", "fixture-review-key")
        monkeypatch.setenv("ETHNOMED_OPERATOR_NAME", "bound-reviewer")
        client = TestClient(app, client=("192.0.2.10", 51000))
        path = "/api/relation-review/source-a"
        assert client.get(path).status_code == 401
        headers = {"Authorization": "Bearer fixture-review-key"}
        queue = client.get(path, headers=headers)
        candidate, = queue.json()["items"]
        path += "/" + candidate["candidate_id"]
        body = _decision(candidate, "accept").model_dump()
        assert client.post(path, headers={**headers, "Origin": "https://other.example"}, json=body).status_code == 403
        result = client.post(path, headers=headers, json=body)
        assert result.status_code == 200, result.text
        assert result.json()["event"]["reviewer"] == "bound-reviewer"
        assert client.post(path, headers=headers, json=body).status_code == 409
        updated = client.get(path, headers=headers).json()
        assert updated["candidate"]["revision"] == 1 and len(updated["events"]) == 1
