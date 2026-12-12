import hashlib
import time
import uuid
from pathlib import Path
from typing import Any

from app.audit import AuditStore
from app.corpus import VERSION as CORPUS_VERSION
from app.corpus import extract
from app.corpus_bundle import write_bundle
from app.workflow_common import WorkflowError, _digest, _operation_state
from app.config import runtime_path
from app import text_release, service


class IngestionWorkflow:
    """Staging-only ingestion flow; publication is an explicit reviewed step."""

    name = "ingestion"

    def __init__(self, store: AuditStore | None = None):
        self.store = store or AuditStore()

    def stage(self, source_path: str | Path, *, operation_key: str | None = None) -> dict[str, Any]:
        path = Path(source_path).expanduser().resolve()
        if not path.is_file():
            raise WorkflowError("source file does not exist")
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        operation_key = operation_key or f"ingest:{CORPUS_VERSION}:{_digest([path.name, digest])}"
        existing = self.store.get_run_by_operation(operation_key)
        if existing:
            return _operation_state(existing, self.name)
        run_id = uuid.uuid4().hex
        state = {
            "run_id": run_id,
            "workflow": self.name,
            "status": "staging",
            "operation_key": operation_key,
            "source_name": path.name,
            "source_sha256": digest,
            "chunks": [],
            "release_id": "staging",
            "created_at": time.time(),
        }
        stored = self.store.create_run(
            run_id=run_id,
            operation_key=operation_key,
            workflow=self.name,
            state=state,
            release_id="staging",
            content_hash=digest,
        )
        if stored["run_id"] != run_id:
            return _operation_state(stored, self.name)
        try:
            pairs = list(extract(raw, path.name))
            if not pairs:
                raise ValueError("no supported corpus sections found")
            state["documents"] = [doc for doc, _ in pairs]
            state["chunks"] = [chunk for _, chunks in pairs for chunk in chunks]
            state["content_hash"] = _digest(state["chunks"])
            state["status"] = "waiting_review"
            self.store.update_run(
                run_id,
                state,
                status=state["status"],
                event=("staged", {"chunk_count": len(state["chunks"]), "content_hash": state["content_hash"]}),
            )
        except (ValueError, RecursionError):
            state["status"] = "failed"
            state["error"] = "invalid_or_empty_corpus"
            self.store.update_run(run_id, state, status="failed", event=("staging_failed", {"error": state["error"]}))
        return state

    def publish_text(self, run_id: str, review: text_release.CorpusReview, *, expected_current: str | None = None) -> dict[str, Any]:
        stored = self.store.get_run(run_id)
        if not stored or stored["workflow"] != self.name:
            raise WorkflowError("unknown ingestion run")
        state = stored["state"]
        if state.get("status") != "ready_to_publish":
            raise WorkflowError("ingestion run is not approved for text publication")
        if service.backend() != "neo4j":
            raise WorkflowError("text publication requires the Neo4j backend")
        bundle_root = runtime_path() / "ingestion-bundles" / run_id
        if not bundle_root.exists():
            bundle_root.parent.mkdir(parents=True, exist_ok=True)
            write_bundle(bundle_root, [[(doc, [chunk for chunk in state["chunks"] if chunk["document_id"] == doc["id"]])]
                                       for doc in state.get("documents", [])])
        try:
            result = text_release.publish(bundle_root, review, expected_current=expected_current)
        except (ValueError, OSError) as exc:
            raise WorkflowError(str(exc)) from exc
        state = {**state, "status": "published_text", "text_release_id": result["release_id"],
                 "text_publish": result, "updated_at": time.time()}
        self.store.update_run(run_id, state, status=state["status"], event=("text_published", {
            "text_release_id": result["release_id"], "counts": result.get("counts", {})
        }))
        return state

    def approve(self, run_id: str, *, reviewer: str) -> dict[str, Any]:
        stored = self.store.get_run(run_id)
        if not stored or stored["workflow"] != self.name:
            raise WorkflowError("unknown ingestion run")
        state = stored["state"]
        if state.get("status") != "waiting_review":
            raise WorkflowError("ingestion run is not waiting for review")
        approval = self.store.approve(
            run_id=run_id,
            gate="ingestion",
            decision="approved",
            content=state["chunks"],
            release_id="staging",
            reviewer=reviewer,
        )
        state["approval"] = approval
        state["status"] = "ready_to_publish"
        self.store.update_run(run_id, state, status=state["status"])
        self.store.append_event(run_id, "approved", {"chunk_count": len(state["chunks"])})
        return state

    def reject(self, run_id: str, *, reviewer: str, reason: str) -> dict[str, Any]:
        stored = self.store.get_run(run_id)
        if not stored or stored["workflow"] != self.name:
            raise WorkflowError("unknown ingestion run")
        state = stored["state"]
        state.update(status="rejected", rejection_reason=reason[:500])
        self.store.approve(
            run_id=run_id,
            gate="ingestion",
            decision="rejected",
            content=state.get("chunks"),
            release_id="staging",
            reviewer=reviewer,
        )
        self.store.update_run(run_id, state, status="rejected")
        self.store.append_event(run_id, "rejected", {"reason": reason[:500]})
        return state
