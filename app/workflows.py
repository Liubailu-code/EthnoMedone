"""Approval-aware research workflow transitions shared by both report engines."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal

from app import hybrid_retrieval, service, tools
from app.audit import REPORT_RUNNABLE_STATUSES, AuditConflict, AuditStore
from app.corpus import VERSION as CORPUS_VERSION, extract
from app.guards import inspect_input, validate_claims


class WorkflowError(RuntimeError):
    pass


class WorkflowConflict(WorkflowError):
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
    checkpoint_version = 2
    runnable = frozenset(REPORT_RUNNABLE_STATUSES)
    waiting = frozenset({"waiting_input", "waiting_scope_review", "waiting_final_review"})

    @staticmethod
    def reviewed_text_available() -> bool:
        return service.backend() == "neo4j" and hybrid_retrieval.enabled()

    def __init__(self, store: AuditStore | None = None, *, max_subjects: int = 5, max_tool_calls: int = 16,
                 engine: str = "deterministic"):
        self.store = store or AuditStore.from_env()
        self.max_subjects = max(2, max_subjects)
        self.max_tool_calls = max(1, max_tool_calls)
        self.engine = engine

    def start(self, question: str, *, subjects: list[str] | None = None,
              operation_key: str | None = None, release_id: str | None = None,
              engine: str = "deterministic", include_reviewed_text: bool = False) -> dict[str, Any]:
        if not isinstance(question, str) or not question.strip():
            raise WorkflowError("question is required")
        if not inspect_input(question).allowed:
            raise WorkflowError("question is outside the research report scope")
        subjects = self._subjects(subjects or [])
        if engine not in {"deterministic", "langgraph"}:
            raise WorkflowError("Unknown report engine")
        if engine == "langgraph":
            self.store.require_postgres()
        request = {"question": question.strip(), "subjects": subjects}
        if include_reviewed_text:
            if len(request["question"]) > 300:
                raise WorkflowError("Reviewed text search requires a question of at most 300 characters")
            request["include_reviewed_text"] = True
        operation_key = operation_key or "report:" + _digest(request)
        existing = self.store.get_run_by_operation(operation_key)
        if existing:
            return self._check_text_option(existing, include_reviewed_text)
        if include_reviewed_text and not self.reviewed_text_available():
            raise WorkflowConflict("Reviewed text search is not enabled for reports on this backend")
        run_id = uuid.uuid4().hex
        context = service.context()
        if context and release_id and release_id != context.core_release_id:
            raise WorkflowConflict("Requested release does not match the active read context")
        state = {
            "run_id": run_id, "workflow": self.name, "question": question.strip(), "subjects": subjects,
            "status": "planning", "release_id": release_id or (context.core_release_id if context else "offline"),
            "checkpoint_version": self.checkpoint_version, "data_backend": service.backend(),
            "report_engine": engine,
            "read_context": context.dict() if context else None,
            "data_kind": service.snapshot_kind(),
            "tool_calls": 0, "trace": [], "candidates": [], "evidence": [], "report": None,
            "created_at": time.time(),
        }
        if include_reviewed_text:
            state["include_reviewed_text"] = True
        stored = self.store.create_run(
            run_id=run_id, operation_key=operation_key, workflow=self.name,
            state=state, release_id=state["release_id"], content_hash=_digest(state),
            event=("workflow_started", {"status": state["status"], "workflow": self.name}),
        )
        return self._check_text_option(stored, include_reviewed_text)

    def _check_text_option(self, stored, requested):
        state = _operation_state(stored, self.name)
        if bool(state.get("include_reviewed_text")) != requested:
            raise WorkflowConflict("This operation key already belongs to a different evidence scope")
        return state

    def get(self, run_id: str) -> dict[str, Any] | None:
        row = self.store.get_run(run_id)
        return row["state"] if row and row["workflow"] == self.name else None

    def _active_state(self, state):
        if state.get("checkpoint_version") != self.checkpoint_version:
            raise WorkflowConflict("Historical report is read-only; start a new run with a new operation key")

    def _subjects(self, values: list[str]) -> list[str]:
        subjects = [item.strip() for item in values if item.strip()]
        if len(subjects) > self.max_subjects or any(len(item) > 300 for item in subjects):
            raise WorkflowError("invalid report subjects")
        return subjects

    @staticmethod
    def report_engine(state) -> str:
        return state.get("report_engine", "deterministic")

    def request_resume(self, run_id: str, *, clarification: list[str] | None = None) -> dict[str, Any]:
        before = self.get(run_id)
        if before is None:
            raise WorkflowError("unknown run")
        if self.report_engine(before) == "deterministic":
            return self.resume(run_id, clarification=clarification)
        if not clarification:
            return before
        if before["status"] != "waiting_input":
            raise WorkflowConflict("Report is not waiting for clarification")
        self._active_state(before)
        subjects = self._subjects(clarification)
        if not subjects:
            raise WorkflowError("report clarification cannot be empty")
        return self._save(before, {**before, "clarification": subjects}, "clarification_pending")

    def _save(self, before, state, status, **kwargs) -> dict[str, Any]:
        state["status"] = status
        state["updated_at"] = time.time()
        try:
            self.store.transition_report(before, state, **kwargs)
        except AuditConflict as exc:
            raise WorkflowConflict(str(exc)) from exc
        return state

    def _call(self, state, audits, name, args, *, reviewed_text=None):
        if state["tool_calls"] >= self.max_tool_calls:
            raise WorkflowError("tool budget exceeded")
        started = time.perf_counter()
        result = (tools.execute(name, args, reviewed_text=reviewed_text) if reviewed_text
                  else tools.execute(name, args))
        elapsed = round((time.perf_counter() - started) * 1000, 2)
        state["tool_calls"] += 1
        state["trace"].append({"step": state["tool_calls"], "tool": name, "status": "completed", "elapsed_ms": elapsed,
                               "arguments": args, "citation_count": len(result.get("citations", []))})
        audits.append((name, args, result, elapsed))
        state["evidence"].extend(result.get("citations", []))
        return result

    def _pin_report_text(self, state):
        if not self.reviewed_text_available():
            raise hybrid_retrieval.RetrievalUnavailable("Reviewed text search is disabled")
        if not state.get("text_release_id"):
            release = hybrid_retrieval.pin_text_release(state["read_context"]["core_release_id"])
            if release is None:
                raise hybrid_retrieval.RetrievalUnavailable("No approved text release is published for this graph release")
            state["text_release_id"] = release

    def _collect_reviewed_text(self, state, audits, entity_ids):
        if not self.reviewed_text_available():
            raise hybrid_retrieval.RetrievalUnavailable("Reviewed text search is disabled")
        release = state["text_release_id"]

        def retrieve(args):
            request = hybrid_retrieval.RetrievalRequest(query=state["question"], text_release_id=release,
                                                        entity_ids=args.entity_ids, limit=args.limit)
            result = hybrid_retrieval.search(request, context=state["read_context"])
            if result.get("status") != "ok" or result.get("text_release_id") != release:
                raise hybrid_retrieval.RetrievalUnavailable("Pinned reviewed text search did not complete")
            return {"status": "ok", "citations": result["items"], "strategy": result["strategy"],
                    "coverage_warnings": result["coverage_warnings"]}

        result = self._call(state, audits, tools.REVIEWED_TEXT_TOOL, {"entity_ids": entity_ids, "limit": 4},
                            reviewed_text=retrieve)
        state["reviewed_text"] = {"text_release_id": release, "strategy": result["strategy"],
                                  "coverage_warnings": result["coverage_warnings"],
                                  "citation_ids": [item["id"] for item in result["citations"]]}

    def advance(self, run_id: str, *, clarification: list[str] | None = None) -> dict[str, Any]:
        state = self.get(run_id)
        if not state:
            raise WorkflowError("unknown run")
        status = state["status"]
        if status in {"completed", "failed", "rejected", "waiting_scope_review", "waiting_final_review"}:
            return state
        self._active_state(state)
        if self.report_engine(state) != self.engine:
            raise WorkflowConflict("Report must be advanced by its configured engine")
        before = deepcopy(state)
        if status == "approved_scope":
            return self._generate(before, state, self._checked_approval(state, "scope"))
        if status == "approved_final":
            return self._save(before, state, "completed", required_approval=self._checked_approval(state, "final"))
        if state["data_backend"] != service.backend():
            raise WorkflowConflict("Report backend changed; resume on the original backend")
        if status in {"planning", "waiting_input", "clarification_pending"}:
            if status == "waiting_input" and not clarification:
                return state
            if status == "clarification_pending":
                clarification = state.pop("clarification")
            if clarification:
                state["subjects"] = self._subjects(clarification)
            if not state["subjects"]:
                return self._save(before, state, "waiting_input") if status == "planning" else before
            if state["read_context"] is None and state["data_backend"] == "neo4j":
                requested = {"core_release_id": state["release_id"]} if state["release_id"] != "offline" else None
                with service.request_scope(requested) as pinned:
                    state["read_context"] = pinned.dict()
                    state["release_id"] = pinned.core_release_id
                    state["data_kind"] = service.snapshot_kind()
            if state.get("include_reviewed_text"):
                self._pin_report_text(state)
            state["candidates"] = []
            state["evidence"] = []
            return self._save(before, state, "gathering")
        if status != "gathering":
            return state

        audits = []
        with service.request_scope(state["read_context"]):
            try:
                candidates = {}
                for subject in state["subjects"]:
                    result = self._call(state, audits, "search_herbs", {"query": subject, "limit": 8})
                    if result.get("resolution", "unique_exact") != "unique_exact" or len(result.get("items", [])) != 1:
                        state["candidates"].append({"query": subject, "items": result.get("items", [])})
                    else:
                        entity = result["items"][0]
                        candidates[entity["id"]] = entity
                if not state["candidates"]:
                    state["entities"] = list(candidates.values())
                    state["entity_citations"] = {}
                    for hid in candidates:
                        from_entity = []
                        for name, limit in (("get_compounds", 20), ("get_targets", 10)):
                            out = self._call(state, audits, name, {"herb_id": hid, "limit": limit})
                            from_entity.extend(item["id"] for item in out.get("citations", []))
                        state["entity_citations"][hid] = list(dict.fromkeys(from_entity))
                    if state.get("include_reviewed_text"):
                        self._collect_reviewed_text(state, audits, list(candidates))
            except WorkflowError as exc:
                state["error"] = str(exc)
                return self._save(before, state, "failed", tool_audits=audits)
        if state["candidates"]:
            return self._save(before, state, "waiting_input", tool_audits=audits)
        state["scope_hash"] = self._review_hash(state, "scope")
        return self._save(before, state, "waiting_scope_review", tool_audits=audits)

    @staticmethod
    def _review_hash(state, gate):
        material = ({"question": state["question"], "entities": state["entities"], "evidence": state["evidence"],
                     "entity_citations": state["entity_citations"]} if gate == "scope" else state["report"])
        approval = {"material": material, "release_id": state["release_id"], "read_context": state["read_context"]}
        if state.get("include_reviewed_text"):
            appendix = state["reviewed_text"] if gate == "scope" else state["report"]["reviewed_text"]
            ids = set(appendix["citation_ids"])
            approval.update(text_release_id=state["text_release_id"], reviewed_text=appendix,
                            excerpts=[item for item in state["evidence"] if item["id"] in ids])
        return _digest(approval)

    def _checked_approval(self, state, gate):
        approval = state.get(f"{gate}_approval")
        if (not approval or approval["decision"] != "approved" or approval["release_id"] != state["release_id"]
                or approval["content_hash"] != self._review_hash(state, gate)):
            raise WorkflowConflict(f"Report {gate} approval is missing or no longer matches the checkpoint")
        return approval

    def _decide(self, run_id, gate, *, reviewer, content_hash, reason=None):
        before = self.get(run_id)
        hash_key = "scope_hash" if gate == "scope" else "report_hash"
        if not before or before["status"] != f"waiting_{gate}_review":
            raise WorkflowConflict(f"Report is not waiting for {gate} approval")
        self._active_state(before)
        if not content_hash or content_hash != before[hash_key] or content_hash != self._review_hash(before, gate):
            raise WorkflowConflict(f"Report {gate} content hash mismatch")
        if not reviewer.strip() or len(reviewer) > 120:
            raise WorkflowError("invalid reviewer")
        decision = "rejected" if reason is not None else "approved"
        approval = {"run_id": run_id, "gate": gate, "decision": decision, "content_hash": content_hash,
                    "release_id": before["release_id"], "reviewer": reviewer.strip()}
        state = {**before, f"{gate}_approval": approval}
        if reason is not None:
            state["rejection_reason"] = reason[:500]
        return self._save(before, state, "rejected" if reason is not None else f"approved_{gate}", approval=approval)

    def approve_scope(self, run_id: str, *, reviewer: str, content_hash: str) -> dict[str, Any]:
        return self._decide(run_id, "scope", reviewer=reviewer, content_hash=content_hash)

    def reject_scope(self, run_id: str, *, reviewer: str, content_hash: str, reason: str) -> dict[str, Any]:
        return self.reject(run_id, gate="scope", reviewer=reviewer, content_hash=content_hash, reason=reason)

    def reject(self, run_id: str, *, gate: Literal["scope", "final"], reviewer: str,
               content_hash: str, reason: str) -> dict[str, Any]:
        if not reason.strip() or len(reason) > 500:
            raise WorkflowError("invalid rejection reason")
        return self._decide(run_id, gate, reviewer=reviewer, content_hash=content_hash, reason=reason.strip())

    def _generate(self, before, state, required_approval):
        evidence = {item["id"]: item for item in state.get("evidence", []) if isinstance(item, dict) and item.get("id")}
        claims = []
        for entity in state.get("entities", []):
            claims.append({"text": f"当前发布范围收录药材 {entity.get('name', entity.get('id'))}（{entity.get('id')}）。",
                           "citation_ids": state["entity_citations"].get(entity["id"], [])[:1]})
        payload = {"claims": claims, "limitations": ["数据库关联不代表临床疗效或因果机制。"]}
        checked, used, violations = validate_claims(payload, evidence, tool_results=state.get("trace", []))
        if violations:
            state["error"] = ";".join(violations)
            return self._save(before, state, "failed", required_approval=required_approval)
        state["report"] = {"title": "科研证据调研报告（草稿）", "claims": checked,
                            "limitations": payload["limitations"], "citation_ids": used,
                            "release_id": state["release_id"], "read_context": state["read_context"], "generated_at": time.time()}
        if state.get("include_reviewed_text"):
            appendix = state["reviewed_text"]
            state["report"]["reviewed_text"] = appendix
            state["report"]["citation_ids"] = list(dict.fromkeys([*used, *appendix["citation_ids"]]))
        state["report_hash"] = self._review_hash(state, "final")
        return self._save(before, state, "waiting_final_review", required_approval=required_approval)

    def approve_final(self, run_id: str, *, reviewer: str, content_hash: str) -> dict[str, Any]:
        return self._decide(run_id, "final", reviewer=reviewer, content_hash=content_hash)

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
