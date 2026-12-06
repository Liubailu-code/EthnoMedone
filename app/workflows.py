"""Recoverable, approval-aware research workflows.

The current deterministic runner can persist report checkpoints in SQLite or
PostgreSQL. It is not yet a LangGraph worker.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from pathlib import Path
from typing import Any

from app import service, tools
from app.audit import AuditStore
from app.corpus import VERSION as CORPUS_VERSION, extract
from app.guards import validate_claims


class WorkflowError(RuntimeError):
    pass


def _operation_state(stored: dict[str, Any], workflow: str) -> dict[str, Any]:
    if stored["workflow"] != workflow:
        raise WorkflowError("operation key belongs to a different workflow")
    return stored["state"]


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()


class ResearchReportWorkflow:
    """Two-gate report workflow with deterministic tool execution."""

    name = "research_report"

    def __init__(self, store: AuditStore | None = None, *, max_subjects: int = 5, max_tool_calls: int = 16):
        self.store = store or AuditStore.from_env()
        self.max_subjects = max(2, max_subjects)
        self.max_tool_calls = max(1, max_tool_calls)

    def start(self, question: str, *, subjects: list[str] | None = None,
              operation_key: str | None = None, release_id: str | None = None) -> dict[str, Any]:
        if not isinstance(question, str) or not question.strip():
            raise WorkflowError("question is required")
        subjects = [str(item).strip() for item in (subjects or []) if str(item).strip()]
        if len(subjects) > self.max_subjects:
            raise WorkflowError("too many subjects")
        operation_key = operation_key or "report:" + _digest({"question": question.strip(), "subjects": subjects})
        existing = self.store.get_run_by_operation(operation_key)
        if existing:
            return _operation_state(existing, self.name)
        run_id = uuid.uuid4().hex
        context = service.context()
        state = {
            "run_id": run_id, "workflow": self.name, "question": question.strip(), "subjects": subjects,
            "status": "planning", "release_id": release_id or (context.core_release_id if context else "offline"),
            "tool_calls": 0, "trace": [], "candidates": [], "evidence": [], "report": None,
            "created_at": time.time(),
        }
        stored = self.store.create_run(
            run_id=run_id, operation_key=operation_key, workflow=self.name,
            state=state, release_id=state["release_id"], content_hash=_digest(state),
            event=("workflow_started", {"status": state["status"], "workflow": self.name}),
        )
        return _operation_state(stored, self.name)

    def get(self, run_id: str) -> dict[str, Any] | None:
        row = self.store.get_run(run_id)
        return row["state"] if row and row["workflow"] == self.name else None

    def _save(self, state: dict[str, Any], status: str | None = None) -> dict[str, Any]:
        if status:
            state["status"] = status
        state["updated_at"] = time.time()
        self.store.update_run(state["run_id"], state, status=state["status"],
                              event=("state_changed", {"status": state["status"]}))
        return state

    def _call(self, state: dict[str, Any], name: str, args: dict[str, Any]) -> dict[str, Any]:
        if state["tool_calls"] >= self.max_tool_calls:
            raise WorkflowError("tool budget exceeded")
        started = time.perf_counter()
        result = tools.execute(name, args)
        elapsed = round((time.perf_counter() - started) * 1000, 2)
        state["tool_calls"] += 1
        state["trace"].append({"step": state["tool_calls"], "tool": name, "status": "completed", "elapsed_ms": elapsed,
                               "arguments": args, "citation_count": len(result.get("citations", []))})
        self.store.record_tool(state["run_id"], name, args, result, elapsed)
        state["evidence"].extend(result.get("citations", []))
        return result

    def advance(self, run_id: str, *, clarification: list[str] | None = None) -> dict[str, Any]:
        state = self.get(run_id)
        if not state:
            raise WorkflowError("unknown run")
        if state["status"] in {"completed", "failed", "rejected"}:
            return state
        try:
            with service.request_scope():
                if state["status"] == "planning":
                    if clarification:
                        state["subjects"] = [str(item).strip() for item in clarification if str(item).strip()]
                    if not state["subjects"]:
                        return self._save(state, "waiting_input")
                    return self._save(state, "gathering")
                if state["status"] == "waiting_input":
                    if not clarification:
                        return state
                    state["subjects"] = [str(item).strip() for item in clarification if str(item).strip()]
                    return self._save(state, "gathering")
                if state["status"] == "gathering":
                    candidates: list[dict[str, Any]] = []
                    for subject in state["subjects"][: self.max_subjects]:
                        result = self._call(state, "search_herbs", {"query": subject, "limit": 8})
                        if result.get("resolution") == "ambiguous" or len(result.get("items", [])) != 1:
                            state["candidates"].append({"query": subject, "items": result.get("items", [])})
                        else:
                            candidates.append(result["items"][0])
                    if state["candidates"]:
                        return self._save(state, "waiting_input")
                    state["entities"] = candidates
                    for entity in candidates:
                        hid = entity["id"]
                        self._call(state, "get_compounds", {"herb_id": hid, "limit": 20})
                        self._call(state, "get_targets", {"herb_id": hid, "limit": 10})
                    state["scope_hash"] = _digest({"question": state["question"], "entities": candidates, "release_id": state["release_id"]})
                    return self._save(state, "waiting_scope_review")
                if state["status"] == "approved_scope":
                    return self._generate(state)
                if state["status"] == "approved_final":
                    return self._save(state, "completed")
                return state
        except Exception as exc:
            state["error"] = str(exc)
            return self._save(state, "failed")

    def approve_scope(self, run_id: str, *, reviewer: str, content_hash: str | None = None) -> dict[str, Any]:
        state = self.get(run_id)
        if not state or state["status"] != "waiting_scope_review":
            raise WorkflowError("run is not waiting for scope approval")
        if content_hash and content_hash != state.get("scope_hash"):
            raise WorkflowError("scope content hash mismatch")
        approval = self.store.approve(run_id=run_id, gate="scope", decision="approved",
                                      content={"entities": state.get("entities"), "question": state["question"]},
                                      release_id=state["release_id"], reviewer=reviewer)
        state["scope_approval"] = approval
        return self._save(state, "approved_scope")

    def reject_scope(self, run_id: str, *, reviewer: str, reason: str) -> dict[str, Any]:
        state = self.get(run_id)
        if not state or state["status"] != "waiting_scope_review":
            raise WorkflowError("run is not waiting for scope approval")
        self.store.approve(run_id=run_id, gate="scope", decision="rejected", content=state.get("entities"),
                           release_id=state["release_id"], reviewer=reviewer)
        state["rejection_reason"] = reason[:500]
        return self._save(state, "rejected")

    def _generate(self, state: dict[str, Any]) -> dict[str, Any]:
        evidence = {item["id"]: item for item in state.get("evidence", []) if isinstance(item, dict) and item.get("id")}
        claims = []
        for entity in state.get("entities", []):
            claims.append({"text": f"当前发布范围收录药材 {entity.get('name', entity.get('id'))}（{entity.get('id')}）。",
                           "citation_ids": list(evidence)[:1]})
        payload = {"claims": claims, "limitations": ["数据库关联不代表临床疗效或因果机制。"]}
        checked, used, violations = validate_claims(payload, evidence, tool_results=state.get("trace", []))
        if violations:
            state["error"] = ";".join(violations)
            return self._save(state, "failed")
        state["report"] = {"title": "科研证据调研报告（草稿）", "claims": checked,
                            "limitations": payload["limitations"], "citation_ids": used,
                            "release_id": state["release_id"], "generated_at": time.time()}
        state["report_hash"] = _digest(state["report"])
        return self._save(state, "waiting_final_review")

    def approve_final(self, run_id: str, *, reviewer: str, content_hash: str | None = None) -> dict[str, Any]:
        state = self.get(run_id)
        if not state or state["status"] != "waiting_final_review" or not state.get("report"):
            raise WorkflowError("run is not waiting for final approval")
        if content_hash and content_hash != state.get("report_hash"):
            raise WorkflowError("report content hash mismatch")
        approval = self.store.approve(run_id=run_id, gate="final", decision="approved", content=state["report"],
                                      release_id=state["release_id"], reviewer=reviewer)
        state["final_approval"] = approval
        return self._save(state, "approved_final")

    def resume(self, run_id: str, **kwargs: Any) -> dict[str, Any]:
        state = self.advance(run_id, clarification=kwargs.get("clarification"))
        if state.get("status") == "approved_scope":
            state = self.advance(run_id)
        if state.get("status") == "approved_final":
            state = self.advance(run_id)
        return state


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
        state = {"run_id": run_id, "workflow": self.name, "status": "staging", "operation_key": operation_key,
                 "source_name": path.name, "source_sha256": digest, "chunks": [], "release_id": "staging",
                 "created_at": time.time()}
        stored = self.store.create_run(run_id=run_id, operation_key=operation_key, workflow=self.name, state=state,
                                       release_id="staging", content_hash=digest)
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
            self.store.update_run(run_id, state, status=state["status"],
                                  event=("staged", {"chunk_count": len(state["chunks"]), "content_hash": state["content_hash"]}))
        except (ValueError, RecursionError):
            state["status"] = "failed"
            state["error"] = "invalid_or_empty_corpus"
            self.store.update_run(run_id, state, status="failed", event=("staging_failed", {"error": state["error"]}))
        return state

    def approve(self, run_id: str, *, reviewer: str) -> dict[str, Any]:
        stored = self.store.get_run(run_id)
        if not stored or stored["workflow"] != self.name:
            raise WorkflowError("unknown ingestion run")
        state = stored["state"]
        if state.get("status") != "waiting_review":
            raise WorkflowError("ingestion run is not waiting for review")
        approval = self.store.approve(run_id=run_id, gate="ingestion", decision="approved", content=state["chunks"],
                                      release_id="staging", reviewer=reviewer)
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
        self.store.approve(run_id=run_id, gate="ingestion", decision="rejected", content=state.get("chunks"),
                           release_id="staging", reviewer=reviewer)
        self.store.update_run(run_id, state, status="rejected")
        self.store.append_event(run_id, "rejected", {"reason": reason[:500]})
        return state
