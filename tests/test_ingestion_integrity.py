import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from app.audit import AuditConflict
from app.corpus import extract
from app.corpus_bundle import verify_bundle, write_bundle
from app.workflows import IngestionWorkflow, WorkflowConflict


def test_legacy_ingestion_approval_survives_a_checkpoint_conflict(store_factory, tmp_path):
    source = tmp_path / "source.md"
    source.write_text("# Sample\nResearch", encoding="utf-8")
    with closing(store_factory()) as store:
        workflow = IngestionWorkflow(store)
        staged = workflow.stage(source)
        run_id = staged["run_id"]
        compact = json.dumps(staged["chunks"], ensure_ascii=False, separators=(",", ":")).encode()
        # An older process wrote the compact digest, then stopped before advancing the run.
        with store._transaction(write=True) as db:
            store._execute(db, "INSERT INTO approvals VALUES (?,?,?,?,?,?,?)",
                           (run_id, "ingestion", "approved", hashlib.sha256(compact).hexdigest(),
                            "staging", "legacy", 1))
        before = store.get_run(run_id)
        with pytest.raises(WorkflowConflict):
            workflow.reject(run_id, version=staged["version"], content_hash=staged["content_hash"],
                            reviewer="fixture", reason="late")
        with pytest.raises(AuditConflict):
            store.approve(run_id=run_id, gate="ingestion", decision="rejected", reviewer="fixture",
                          content=staged["chunks"], release_id="staging")
        assert before == store.get_run(run_id)
        assert [e["type"] for e in store.replay_events(run_id)] == ["staged"]
        assert store.approval_valid(run_id=run_id, gate="ingestion", content=staged["chunks"], release_id="staging")


def test_opposite_ingestion_decisions_are_serialized(store_factory, tmp_path, monkeypatch):
    source = tmp_path / "source.md"
    source.write_text("# Sample\nResearch", encoding="utf-8")
    with closing(store_factory()) as store:
        workflow = IngestionWorkflow(store)
        staged = workflow.stage(source)
        run_id = staged["run_id"]
        before = store.get_run(run_id)
        review = {"version": before["version"], "content_hash": staged["content_hash"], "reviewer": "fixture"}

        # Both reviewers have read the same waiting checkpoint before either writes.
        barrier = Barrier(2)
        read = store.get_run

        def synchronized_read(key):
            value = read(key)
            barrier.wait(timeout=5)
            return value

        def decide(reject):
            try:
                if reject:
                    return workflow.reject(run_id, **review, reason="invalid")["status"]
                return workflow.approve(run_id, **review)["status"]
            except WorkflowConflict:
                return "conflict"

        with monkeypatch.context() as sandbox, ThreadPoolExecutor(max_workers=2) as pool:
            sandbox.setattr(store, "get_run", synchronized_read)
            results = list(pool.map(decide, (False, True)))
        after = store.get_run(run_id)
        assert results.count("conflict") == 1 and after["status"] in results
        assert after["version"] == before["version"] + 1
        decision = "approved" if after["status"] == "ready_to_publish" else "rejected"
        assert [e["type"] for e in store.replay_events(run_id)] == ["staged", decision]
        assert after["state"]["approval"]["decision"] == decision
        assert store.approval_valid(run_id=run_id, gate="ingestion", content=staged["chunks"],
                                    release_id="staging") == (decision == "approved")


def test_ingestion_rolls_back_event_failure_and_protects_rejection(store_factory, tmp_path, monkeypatch):
    source = tmp_path / "source.md"
    source.write_text("# Sample\nResearch", encoding="utf-8")
    with closing(store_factory()) as store:
        workflow = IngestionWorkflow(store)
        staged = workflow.stage(source)
        run_id = staged["run_id"]
        before = store.get_run(run_id)
        review = {"version": before["version"], "content_hash": staged["content_hash"], "reviewer": "fixture"}

        def interrupted(*args):
            raise RuntimeError("event interrupted")

        with monkeypatch.context() as sandbox, pytest.raises(RuntimeError, match="event interrupted"):
            sandbox.setattr(store, "_append_event", interrupted)
            workflow.approve(run_id, **review)
        assert store.get_run(run_id) == before
        assert not store.approval_valid(run_id=run_id, gate="ingestion", content=staged["chunks"], release_id="staging")
        rejected = workflow.reject(run_id, **review, reason="unverified")
        with pytest.raises(WorkflowConflict):
            workflow.reject(run_id, **{**review, "version": rejected["version"]}, reason="changed")
        assert store.get_run(run_id)["state"]["rejection_reason"] == "unverified"
        assert [e["type"] for e in store.replay_events(run_id)] == ["staged", "rejected"]


def test_interrupted_or_invalid_bundle_is_never_published(tmp_path):
    output = tmp_path / "bundle"
    doc, chunks = next(extract(b"# Sample\nResearch", "sample.md"))

    def interrupted():
        yield doc, chunks
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        write_bundle(output, [interrupted()])
    assert not list(tmp_path.iterdir())
    with pytest.raises(ValueError, match="invalid chunk content"):
        write_bundle(output, [[(doc, [{**chunks[0], "text": "tampered"}])]])
    assert not list(tmp_path.iterdir())
    manifest = write_bundle(output, [[(doc, chunks)]])
    with pytest.raises(FileExistsError):
        write_bundle(output, [interrupted()])
    assert verify_bundle(output) == manifest
