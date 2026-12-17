import hashlib
import time
import uuid
from pathlib import Path
from typing import Any

from app.audit import AuditConflict, AuditStore
from app.corpus import VERSION as CORPUS_VERSION
from app.corpus import extract
from app.corpus_bundle import write_bundle
from app.workflow_common import WorkflowConflict, WorkflowError, _digest, _operation_state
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
            return {**_operation_state(existing, self.name), "version": existing["version"]}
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
            return {**_operation_state(stored, self.name), "version": stored["version"]}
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
        return {**state, "version": stored["version"] + 1}

    def publish_text(self, run_id: str, review: text_release.CorpusReview, *, expected_current: str | None = None) -> dict[str, Any]:
        stored = self.store.get_run(run_id)
        if not stored or stored["workflow"] != self.name:
            raise WorkflowError("unknown ingestion run")
        state = stored["state"]
        if (state.get("status") != "ready_to_publish" or stored["status"] != "ready_to_publish"
                or not self.store.approval_valid(run_id=run_id, gate="ingestion",
                                                 content=state["chunks"], release_id="staging")):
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
        return {**state, "version": stored["version"] + 1}

    def approve(self, run_id: str, *, reviewer: str, version: int, content_hash: str) -> dict[str, Any]:
        return self._decide(run_id, reviewer=reviewer, version=version, content_hash=content_hash, reason=None)

    def reject(self, run_id: str, *, reviewer: str, version: int, content_hash: str, reason: str) -> dict[str, Any]:
        if not reason or not reason.strip():
            raise WorkflowError("a rejection reason is required")
        return self._decide(run_id, reviewer=reviewer, version=version, content_hash=content_hash, reason=reason[:500])

    def _decide(self, run_id: str, *, reviewer: str, version: int, content_hash: str,
                reason: str | None) -> dict[str, Any]:
        stored = self.store.get_run(run_id)
        if not stored or stored["workflow"] != self.name:
            raise WorkflowError("unknown ingestion run")
        state = stored["state"]
        if (stored["status"] != "waiting_review" or state.get("status") != "waiting_review"
                or state.get("run_id") != run_id or stored["version"] != version
                or state.get("content_hash") != content_hash or _digest(state["chunks"]) != content_hash):
            raise WorkflowConflict("ingestion checkpoint changed, reload and review the staged content")
        decision = "approved" if reason is None else "rejected"
        state["approval"] = {
            "run_id": run_id, "gate": "ingestion", "decision": decision, "reviewer": reviewer,
            "content_hash": content_hash, "release_id": "staging", "version": version,
        }
        state["status"] = "ready_to_publish" if reason is None else "rejected"
        event = {"version": version, "content_hash": content_hash, "chunk_count": len(state["chunks"])}
        if reason is not None:
            state["rejection_reason"] = event["reason"] = reason
        try:
            self.store.transition_ingestion(state, version=version, event=event)
        except AuditConflict as exc:
            raise WorkflowConflict(str(exc)) from exc
        return {**state, "version": version + 1}
