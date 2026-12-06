"""Recoverable, approval-aware research workflows.

The implementation is intentionally runnable without LangGraph/PostgreSQL.  If
those optional services are installed, their adapters can use the same state
and event contracts.  Every side effect is keyed by ``operation_key`` and all
human approvals are bound to a content hash and release id.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

from app import service, tools
from app.audit import AuditStore
from app.guards import validate_claims


class WorkflowError(RuntimeError):
    pass


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()


class ResearchReportWorkflow:
    """Two-gate report workflow with deterministic tool execution."""

    name = "research_report"

    def __init__(self, store: AuditStore | None = None, *, max_subjects: int = 5, max_tool_calls: int = 16):
        self.store = store or AuditStore()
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
        existing = self._existing(operation_key)
        if existing:
            return existing
        run_id = uuid.uuid4().hex
        state = {
            "run_id": run_id, "workflow": self.name, "question": question.strip(), "subjects": subjects,
            "status": "planning", "release_id": release_id or service.context().core_release_id if service.context() else "offline",
            "tool_calls": 0, "trace": [], "candidates": [], "evidence": [], "report": None,
            "created_at": time.time(),
        }
        self.store.create_run(run_id=run_id, operation_key=operation_key, workflow=self.name,
                              state=state, release_id=state["release_id"], content_hash=_digest(state))
        self._event(run_id, "workflow_started", {"status": state["status"], "workflow": self.name})
        return state

    def _existing(self, operation_key: str) -> dict[str, Any] | None:
        # AuditStore intentionally exposes operation-key lookup through the
        # database only internally, so use a small query-safe helper here.
        import sqlite3
        with sqlite3.connect(self.store.path) as db:
            row = db.execute("SELECT run_id FROM workflow_runs WHERE operation_key=?", (operation_key,)).fetchone()
        return self.get(row[0]) if row else None

    def get(self, run_id: str) -> dict[str, Any] | None:
        row = self.store.get_run(run_id)
        return row["state"] if row else None

    def _event(self, run_id: str, kind: str, payload: dict[str, Any]) -> None:
        self.store.append_event(run_id, kind, payload)

    def _save(self, state: dict[str, Any], status: str | None = None) -> dict[str, Any]:
        if status:
            state["status"] = status
        state["updated_at"] = time.time()
        self.store.update_run(state["run_id"], state, status=state["status"])
        self._event(state["run_id"], "state_changed", {"status": state["status"]})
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


def chunk_json_record(record: dict[str, Any], *, source_name: str, source_sha256: str) -> list[dict[str, Any]]:
    """Semantic field chunking for structured ethnic-medicine records."""
    fields = ("textual_research", "ethnic_medical_theory", "chemical_and_pharmacology",
              "toxicology_and_contraindications", "literature_tracing")
    chunks = []
    for section in fields:
        value = record.get(section)
        if value is None or value == "":
            continue
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        chunks.append({"id": "chunk:" + _digest({"source": source_sha256, "section": section, "text": text})[:24],
                       "source_name": source_name, "section_type": section, "text": text,
                       "safety_class": "clinical_restricted" if section in {"toxicology_and_contraindications"} else "research",
                       "source_sha256": source_sha256, "review_status": "extracted_unverified"})
    return chunks


def chunk_markdown(text: str, *, source_name: str, source_sha256: str) -> list[dict[str, Any]]:
    """Heading-aware Markdown chunks with one-based line locators."""
    lines = text.splitlines()
    chunks: list[dict[str, Any]] = []
    start = None
    heading = "document"
    for number, line in enumerate(lines + [""], 1):
        if line.startswith("#") and start is not None:
            body = "\n".join(lines[start - 1:number - 2]).strip()
            if body and not re.search(r"目录|编委|CIP|封面", heading + body[:100]):
                chunks.append({"id": "chunk:" + _digest({"source": source_sha256, "start": start, "end": number - 1})[:24],
                               "source_name": source_name, "section_type": heading.lstrip("# ") or "document",
                               "text": body, "locator": f"{source_name}:L{start}-L{number - 1}",
                               "safety_class": "research", "source_sha256": source_sha256,
                               "review_status": "extracted_unverified"})
            heading, start = line, number + 1
        elif start is None and line.strip():
            heading, start = "document", number
    return chunks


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
        operation_key = operation_key or f"ingest:{digest}"
        existing = self._existing(operation_key)
        if existing:
            return existing
        run_id = uuid.uuid4().hex
        state = {"run_id": run_id, "workflow": self.name, "status": "staging", "operation_key": operation_key,
                 "source_name": path.name, "source_sha256": digest, "chunks": [], "release_id": "staging",
                 "created_at": time.time()}
        self.store.create_run(run_id=run_id, operation_key=operation_key, workflow=self.name, state=state,
                              release_id="staging", content_hash=digest)
        try:
            if path.suffix.lower() == ".json":
                payload = json.loads(raw.decode("utf-8"))
                records = payload if isinstance(payload, list) else [payload]
                state["chunks"] = [chunk for record in records if isinstance(record, dict)
                                    for chunk in chunk_json_record(record, source_name=path.name, source_sha256=digest)]
            elif path.suffix.lower() in {".md", ".markdown", ".txt"}:
                state["chunks"] = chunk_markdown(raw.decode("utf-8", errors="replace"), source_name=path.name, source_sha256=digest)
            else:
                raise WorkflowError("unsupported source format; PDF parsing is an optional Docling adapter")
            state["content_hash"] = _digest(state["chunks"])
            state["status"] = "waiting_review"
            self.store.update_run(run_id, state, status=state["status"])
            self.store.append_event(run_id, "staged", {"chunk_count": len(state["chunks"]), "content_hash": state["content_hash"]})
        except Exception as exc:
            state["status"] = "failed"
            state["error"] = str(exc)
            self.store.update_run(run_id, state, status="failed")
            self.store.append_event(run_id, "staging_failed", {"error": str(exc)})
        return state

    def _existing(self, operation_key: str) -> dict[str, Any] | None:
        import sqlite3
        with sqlite3.connect(self.store.path) as db:
            row = db.execute("SELECT run_id FROM workflow_runs WHERE operation_key=?", (operation_key,)).fetchone()
        if not row:
            return None
        stored = self.store.get_run(row[0])
        return stored["state"] if stored else None

    def approve(self, run_id: str, *, reviewer: str) -> dict[str, Any]:
        stored = self.store.get_run(run_id)
        if not stored:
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
        if not stored:
            raise WorkflowError("unknown ingestion run")
        state = stored["state"]
        state.update(status="rejected", rejection_reason=reason[:500])
        self.store.approve(run_id=run_id, gate="ingestion", decision="rejected", content=state.get("chunks"),
                           release_id="staging", reviewer=reviewer)
        self.store.update_run(run_id, state, status="rejected")
        self.store.append_event(run_id, "rejected", {"reason": reason[:500]})
        return state
