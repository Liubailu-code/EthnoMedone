"""Approval-aware research workflow transitions."""

from __future__ import annotations

import re
import time
import uuid
from copy import deepcopy
from typing import Any, Literal

from app import graph, hybrid_retrieval, observability, query_embeddings, report_draft, service, tools
from app.audit import REPORT_RUNNABLE_STATUSES, REPORT_WORKER_ENGINES, AuditConflict, AuditStore, ReportCheckpoint
from app.guards import inspect_input, inspect_online_input, validate_claims
from app.query_intent import ClarifyQuery, describe_targets, parse_question
from app.text_rerank import RerankUnavailable, configured_reranker
from app.workflow_common import WorkflowConflict, WorkflowError, _digest, _operation_state

ReportTextMode = Literal["lexical", "hybrid", "hybrid-rerank"]
ReportDraftMode = Literal["deterministic", "llm"]


def _report_intent(question):
    try:
        intent = parse_question(question)
    except ClarifyQuery as exc:
        raise WorkflowError(str(exc)) from exc
    if service.backend() == "sqlite-baseline" and (intent.targets or intent.comparison):
        raise WorkflowError("历史子集报告仅支持药材与成分清单，请使用图数据库进行靶点统计或共同成分分析。")
    return intent


def _compound_records(result):
    """Match each displayed name to its own source, independent of evidence ordering."""
    rows = result.get("items", result.get("herb", {}).get("compounds", []))
    by_relation = {
        entry.get("record", {}).get("assertion_id") or entry["id"]: entry
        for entry in result.get("citations", [])[1:]
    }
    records = []
    for row in rows:
        item = row.get("item", row)
        name = item.get("name") or item["id"]
        relation = row.get("relation_id") or f"hc:{result['herb']['id']}:{item['id']}"
        doc = by_relation.get(relation)
        if (doc and doc.get("source") == "SYNTHETIC" and doc["id"].startswith("hc:")
                and name not in doc.get("text", "") and item["id"] in doc.get("text", "")):
            # Legacy SQLite demos only attested to the endpoint IDs.
            name = item["id"]
        if not doc or name not in doc.get("text", ""):
            raise WorkflowError("缺少能核对成分名称的关系证据，请检查所选版本。")
        records.append({"id": item["id"], "name": name, "citation_id": doc["id"]})
    return records


class ResearchReportWorkflow:
    """Two-gate report workflow with deterministic tool execution."""

    name = "research_report"
    checkpoint_version = 2
    temporal_version = "temporal-v1"
    runnable = frozenset(REPORT_RUNNABLE_STATUSES) | {"drafting_validation"}
    waiting = frozenset({"waiting_input", "waiting_scope_review", "waiting_final_review"})
    terminal = frozenset({"completed", "failed", "rejected", "cancelled"})

    @staticmethod
    def reviewed_text_available() -> bool:
        return service.backend() == "neo4j" and hybrid_retrieval.enabled()

    @classmethod
    def reviewed_text_modes(cls) -> list[ReportTextMode]:
        if not cls.reviewed_text_available():
            return []
        modes: list[ReportTextMode] = ["lexical"]
        try:
            query_embeddings.configured_encoder()
        except hybrid_retrieval.RetrievalUnavailable:
            return modes
        modes.append("hybrid")
        try:
            cls._report_reranker()
        except hybrid_retrieval.RetrievalUnavailable:
            return modes
        return [*modes, "hybrid-rerank"]

    def llm_draft_available(self, engine: str) -> bool:
        if (
            engine not in REPORT_WORKER_ENGINES
            or self.store.backend != "postgresql"
            or not self.reviewed_text_available()
        ):
            return False
        try:
            report_draft.configured_adapter()
        except report_draft.DraftUnavailable:
            return False
        return True

    def __init__(
        self,
        store: AuditStore | None = None,
        *,
        max_subjects: int = 5,
        max_tool_calls: int = 16,
        engine: str = "deterministic",
        activity_operation: str | None = None,
    ):
        self.store = store or AuditStore.from_env()
        self.max_subjects = max(2, max_subjects)
        self.max_tool_calls = max(1, max_tool_calls)
        self.engine = engine
        self.activity_operation = activity_operation

    def start(
        self,
        question: str,
        *,
        subjects: list[str] | None = None,
        operation_key: str | None = None,
        release_id: str | None = None,
        engine: str = "deterministic",
        include_reviewed_text: bool = False,
        text_mode: ReportTextMode = "lexical",
        draft_mode: ReportDraftMode = "deterministic",
    ) -> dict[str, Any]:
        if not isinstance(question, str) or not question.strip():
            raise WorkflowError("question is required")
        input_guard = inspect_online_input if draft_mode == "llm" or text_mode != "lexical" else inspect_input
        if not input_guard(question).allowed:
            raise WorkflowError("question is outside the research report scope")
        _report_intent(question)
        subjects = self._subjects(subjects or [])
        if engine != "deterministic" and engine not in REPORT_WORKER_ENGINES:
            raise WorkflowError("Unknown report engine")
        if text_mode not in {"lexical", "hybrid", "hybrid-rerank"} or (
            text_mode != "lexical" and not include_reviewed_text
        ):
            raise WorkflowError("Hybrid ranking requires opt-in to reviewed text")
        if draft_mode not in {"deterministic", "llm"} or (draft_mode == "llm" and not include_reviewed_text):
            raise WorkflowError("Model drafting requires opt-in to reviewed text")
        if draft_mode == "llm" and engine not in REPORT_WORKER_ENGINES:
            raise WorkflowConflict("Model drafting requires the background report worker")
        if engine in REPORT_WORKER_ENGINES:
            self.store.require_postgres()
        request = {"question": question.strip(), "subjects": subjects}
        if include_reviewed_text:
            if len(request["question"]) > 300:
                raise WorkflowError("Reviewed text search requires a question of at most 300 characters")
            request["include_reviewed_text"] = True
        if text_mode != "lexical":
            request["text_mode"] = text_mode
        if draft_mode == "llm":
            request["draft_mode"] = draft_mode
        request_hash = _digest(request)
        operation_key = operation_key or "report:" + request_hash
        existing = self.store.get_run_by_operation(operation_key)
        if existing:
            return self._check_request(existing, request, request_hash, engine, release_id)
        if include_reviewed_text and not self.reviewed_text_available():
            raise WorkflowConflict("Reviewed text search is not enabled for reports on this backend")
        ranking = None
        if text_mode != "lexical":
            ranking = {"mode": text_mode, "query_encoder": query_embeddings.configured_encoder().binding()}
            if text_mode == "hybrid-rerank":
                _, ranking["reranker_sha256"] = self._report_reranker()
        drafting = report_draft.binding(report_draft.configured_adapter()) if draft_mode == "llm" else None
        run_id = uuid.uuid4().hex
        if engine == "temporal":
            with service.request_scope({"core_release_id": release_id} if release_id else None) as pinned:
                context = pinned
                data_kind = service.snapshot_kind()
        else:
            context = service.context()
            data_kind = service.snapshot_kind()
        if context and release_id and release_id != context.core_release_id:
            raise WorkflowConflict("Requested release does not match the active read context")
        state = {
            "run_id": run_id,
            "workflow": self.name,
            "initial_request_hash": request_hash,
            "question": question.strip(),
            "subjects": subjects,
            "status": "created" if engine == "temporal" else "planning",
            "release_id": release_id or (context.core_release_id if context else "offline"),
            "checkpoint_version": self.checkpoint_version,
            "data_backend": service.backend(),
            "report_engine": engine,
            "read_context": context.dict() if context else None,
            "data_kind": data_kind,
            "engine_version": self.temporal_version if engine == "temporal" else "deterministic-v2",
            "workflow_id": "ethnomed-report-" + run_id if engine == "temporal" else None,
            "temporal_run_id": None,
            "tool_calls": 0,
            "trace": [],
            "candidates": [],
            "evidence": [],
            "report": None,
            "created_at": time.time(),
        }
        if include_reviewed_text:
            state["include_reviewed_text"] = True
            if engine == "temporal":
                self._pin_report_text(state)
        if ranking is not None:
            state["text_ranking"] = ranking
        if drafting is not None:
            state["draft_generation"] = drafting
        stored = self.store.create_run(
            run_id=run_id,
            operation_key=operation_key,
            workflow=self.name,
            state=state,
            release_id=state["release_id"],
            content_hash=_digest(state),
            event=("workflow_started", {"status": state["status"], "workflow": self.name}),
        )
        # A concurrent creator can win the insert after the lookup above.
        return self._check_request(stored, request, request_hash, engine, release_id)

    def _check_request(self, stored, request, request_hash, engine, release_id):
        state = _operation_state(stored, self.name)
        original = state.get("initial_request_hash")
        if original is None:
            # Older checkpoints retain only the most recently confirmed
            # subjects. Permit a replay only when the saved request matches.
            matches = (
                state.get("question") == request["question"]
                and state.get("subjects", []) == request["subjects"]
                and bool(state.get("include_reviewed_text")) == request.get("include_reviewed_text", False)
                and state.get("text_ranking", {}).get("mode", "lexical") == request.get("text_mode", "lexical")
                and bool(state.get("draft_generation")) == (request.get("draft_mode") == "llm")
            )
        else:
            matches = original == request_hash
        if (not matches or self.report_engine(state) != engine
                or (release_id and release_id != state.get("release_id"))):
            raise WorkflowConflict("创建键已用于其他报告请求。请使用原始问题和药材重试，或更换创建键。")
        return state

    def get(self, run_id: str) -> dict[str, Any] | None:
        row = self.store.get_run(run_id)
        if not row or row["workflow"] != self.name:
            return None
        state = ReportCheckpoint(row)
        if self.report_engine(state) == "temporal":
            state["version"] = state.version
        return state

    def _active_state(self, state):
        engine = self.report_engine(state)
        if (state.get("checkpoint_version") != self.checkpoint_version or engine == "langgraph"
                or engine == "temporal" and state.get("engine_version") != self.temporal_version):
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

    def cancel(self, run_id: str) -> dict[str, Any] | None:
        before = self.get(run_id)
        if before is None or before["status"] == "cancelled":
            return before
        self._active_state(before)
        if before["status"] not in self.runnable | self.waiting | {"created"}:
            raise WorkflowConflict("Report cannot be cancelled in its current state")
        try:
            return self._save(before, dict(before), "cancelled")
        except WorkflowConflict:
            latest = self.get(run_id)
            if latest and latest["status"] == "cancelled":
                return latest
            raise

    def _save(self, before, state, status, **kwargs) -> dict[str, Any]:
        state["status"] = status
        if self.report_engine(state) == "temporal":
            if self.activity_operation is None:
                raise WorkflowConflict("This report can only be changed by its Temporal Activity")
            state["version"] = before.version + 1
        state["updated_at"] = time.time()
        if not kwargs.get("attempt_count"):
            state.pop("retry", None)
            if status != "failed":
                state.pop("error", None)
        with observability.span(
            "report.transition",
            "chain",
            run_id=state["run_id"],
            phase=before["status"],
            engine=self.report_engine(state),
        ) as note:
            try:
                self.store.transition_report(before, state, operation_key=self.activity_operation, **kwargs)
            except AuditConflict as exc:
                raise WorkflowConflict(str(exc)) from exc
            note(status=status, tool_calls=state.get("tool_calls", 0))
        return state

    def _call(self, state, audits, name, args, *, reviewed_text=None):
        if self.store.run_status(state["run_id"]) == "cancelled":
            raise WorkflowConflict("Report was cancelled")
        if state["tool_calls"] >= self.max_tool_calls:
            raise WorkflowError("tool budget exceeded")
        started = time.perf_counter()
        result = tools.execute(name, args, reviewed_text=reviewed_text) if reviewed_text else tools.execute(name, args)
        elapsed = round((time.perf_counter() - started) * 1000, 2)
        state["tool_calls"] += 1
        state["trace"].append(
            {
                "step": state["tool_calls"],
                "tool": name,
                "status": "completed",
                "elapsed_ms": elapsed,
                "arguments": args,
                "citation_count": len(result.get("citations", [])),
            }
        )
        audits.append((name, args, result, elapsed))
        state["evidence"].extend(result.get("citations", []))
        return result

    def _pin_report_text(self, state):
        if not self.reviewed_text_available():
            raise hybrid_retrieval.RetrievalUnavailable("Reviewed text search is disabled")
        if not state.get("text_release_id"):
            release = hybrid_retrieval.pin_text_release(state["read_context"]["core_release_id"])
            if release is None:
                raise hybrid_retrieval.RetrievalUnavailable(
                    "No approved text release is published for this graph release"
                )
            state["text_release_id"] = release

    @staticmethod
    def _report_reranker():
        try:
            reranker = configured_reranker()
        except RerankUnavailable as exc:
            raise hybrid_retrieval.RetrievalUnavailable(str(exc)) from None
        config = reranker.adapter.config
        return reranker, query_embeddings.provider_fingerprint(config.base_url, config.model)

    def _collect_reviewed_text(self, state, audits, entity_ids):
        if not self.reviewed_text_available():
            raise hybrid_retrieval.RetrievalUnavailable("Reviewed text search is disabled")
        release = state["text_release_id"]
        ranking = state.get("text_ranking")

        def retrieve(args):
            options, reranker = {}, None
            if ranking:
                encoder = query_embeddings.configured_encoder()
                if encoder.binding() != ranking["query_encoder"]:
                    raise hybrid_retrieval.RetrievalUnavailable("Query embedding configuration changed for this report")
                if ranking["mode"] == "hybrid-rerank":
                    reranker, fingerprint = self._report_reranker()
                    if fingerprint != ranking["reranker_sha256"]:
                        raise hybrid_retrieval.RetrievalUnavailable("Rerank configuration changed for this report")
                embedding = encoder.encode(state["question"])
                if self.store.run_status(state["run_id"]) == "cancelled":
                    raise WorkflowConflict("Report was cancelled")
                options = {"mode": "hybrid", "rerank": reranker is not None, **embedding.model_dump()}
            request = hybrid_retrieval.RetrievalRequest(
                query=state["question"],
                text_release_id=release,
                entity_ids=args.entity_ids,
                limit=args.limit,
                **options,
            )
            kwargs = {"reranker": reranker} if reranker else {}
            result = hybrid_retrieval.search(request, context=state["read_context"], **kwargs)
            if result.get("status") != "ok" or result.get("text_release_id") != release:
                raise hybrid_retrieval.RetrievalUnavailable("Pinned reviewed text search did not complete")
            metrics = {key: result[key] for key in ("dense_strategy", "rerank") if key in result} if ranking else {}
            return {
                "status": "ok",
                "citations": result["items"],
                "strategy": result["strategy"],
                **metrics,
                "coverage_warnings": result["coverage_warnings"],
            }

        result = self._call(
            state, audits, tools.REVIEWED_TEXT_TOOL, {"entity_ids": entity_ids, "limit": 4}, reviewed_text=retrieve
        )
        state["reviewed_text"] = {
            "text_release_id": release,
            "strategy": result["strategy"],
            "coverage_warnings": result["coverage_warnings"],
            "citation_ids": [item["id"] for item in result["citations"]],
        }
        if ranking:
            state["reviewed_text"].update(ranking=ranking, dense_strategy=result.get("dense_strategy"))
            if "rerank" in result:
                state["reviewed_text"]["rerank"] = result["rerank"]

    def advance(self, run_id: str, *, clarification: list[str] | None = None) -> dict[str, Any]:
        return self._advance(run_id, clarification=clarification)

    def _advance(self, run_id: str, *, clarification: list[str] | None = None) -> dict[str, Any]:
        state = self.get(run_id)
        if not state:
            raise WorkflowError("unknown run")
        status = state["status"]
        if status in self.terminal or status in {"waiting_scope_review", "waiting_final_review"}:
            return state
        self._active_state(state)
        state_engine = self.report_engine(state)
        if state_engine != self.engine and not {state_engine, self.engine} <= REPORT_WORKER_ENGINES:
            raise WorkflowConflict("Report must be advanced by its configured engine")
        before = deepcopy(state)
        if status == "approved_scope":
            return self._generate(before, state, self._checked_approval(state, "scope"))
        if status == "drafting_validation":
            return self._validate_draft(before, state, self._checked_approval(state, "scope"))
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
            if state_engine == "temporal":
                audits = []
                with service.request_scope(state["read_context"]):
                    self._resolve_subjects(state, audits)
                if state["candidates"]:
                    return self._save(before, state, "waiting_input", tool_audits=audits)
                state.pop("graph_evidence_collected", None)
                return self._save(before, state, "gathering", tool_audits=audits)
            state.pop("graph_evidence_collected", None)
            return self._save(before, state, "gathering")
        if status != "gathering":
            return state

        audits = []
        with service.request_scope(state["read_context"]):
            try:
                if not state.get("graph_evidence_collected"):
                    self._collect_graph(state, audits, resolved=state_engine == "temporal")
                    if state["candidates"]:
                        return self._save(before, state, "waiting_input", tool_audits=audits)
                    if state.get("include_reviewed_text") and state_engine in REPORT_WORKER_ENGINES:
                        state["graph_evidence_collected"] = True
                        return self._save(
                            before, state, "gathering", tool_audits=audits, event_type="graph_evidence_collected"
                        )
                if state.get("include_reviewed_text"):
                    self._collect_reviewed_text(state, audits, [entity["id"] for entity in state["entities"]])
            except WorkflowConflict:
                raise
            except WorkflowError as exc:
                state["error"] = str(exc)
                return self._save(before, state, "failed", tool_audits=audits)
        if state.get("draft_generation"):
            state["draft_candidate_ids"] = list(report_draft.candidates(state))
            if not state["draft_candidate_ids"]:
                state["error"] = "draft_no_eligible_evidence"
                return self._save(before, state, "failed", tool_audits=audits)
        state["scope_hash"] = self._review_hash(state, "scope")
        return self._save(before, state, "waiting_scope_review", tool_audits=audits)

    def _resolve_subjects(self, state, audits):
        entities = {}
        for subject in state["subjects"]:
            result = self._call(state, audits, "search_herbs", {"query": subject, "limit": 8})
            items = result.get("items", [])
            if result.get("resolution", "unique_exact") != "unique_exact" or len(items) != 1:
                state["candidates"].append({"query": subject, "items": items})
            else:
                entities[items[0]["id"]] = items[0]
        if state["candidates"]:
            return
        state["entities"] = list(entities.values())

    def _collect_graph(self, state, audits, *, resolved=False):
        if not resolved:
            self._resolve_subjects(state, audits)
        if state["candidates"]:
            return
        entities = {entity["id"]: entity for entity in state["entities"]}
        intent = _report_intent(state["question"])
        requested = set(re.findall(r"H[0-9]{7}", state["question"].upper()))
        if requested - entities.keys():
            raise WorkflowError("问题中的药材 ID 与已选主体不符，请核对后重新提交。")
        if not requested and intent.subject and re.search(r"有哪些|有什么|有几个", state["question"]):
            known = {name.casefold() for name in state["subjects"]}
            for entity in entities.values():
                known.update(str(entity.get(key) or "").casefold() for key in ("name", "latin_name"))
            if any(name.strip().casefold() not in known for name in re.split(r"[和与、及]", intent.subject)):
                raise WorkflowError("问题中的名称与已选主体不符，请使用已选药材名称或业务 ID。")
        if intent.comparison and len(entities) < 2:
            raise WorkflowError("比较需要至少两味不同药材。")
        include_common = intent.comparison and intent.compounds
        paths = intent.targets and "路径" in state["question"]
        state["query_scope"] = {
            "compounds": intent.compounds, "common_compounds": include_common,
            "targets": intent.targets, "paths": paths, "target_filters": intent.target_filters(),
        }
        state["entity_citations"] = {}
        state["entity_analysis"] = {}
        # An overview preserves both evidence channels. Specific questions
        # gather only the requested relations, never unfiltered substitutes.
        overview = not (intent.compounds or intent.targets)
        for herb_id in entities:
            citation_ids = []
            analysis = {}
            if overview or intent.compounds:
                result = self._call(state, audits, "get_compounds", {"herb_id": herb_id, "limit": 20})
                citation_ids.extend(item["id"] for item in result.get("citations", []))
                analysis["compound_total"] = result.get("total", result.get("herb", {}).get("compound_count"))
                if intent.compounds and not include_common:
                    if analysis["compound_total"] is None or not citation_ids:
                        raise WorkflowError("当前版本缺少成分计数凭据。")
                    analysis["compound_count_id"] = citation_ids[0]
                    analysis["compound_records"] = _compound_records(result)
                    overview_doc = result["citations"][0]
                    if (state["data_backend"] == "sqlite-baseline" and state.get("data_kind") == "synthetic"
                            and overview_doc["id"] == f"herb:{herb_id}"
                            and f"程序构造关系为{analysis['compound_total']}条" in overview_doc.get("text", "")):
                        # Quote the original synthetic scope; this snapshot's
                        # overview did not explicitly name the relation type.
                        analysis["compound_overview"] = overview_doc["text"]
            if overview or paths:
                result = self._call(state, audits, "get_targets", {"herb_id": herb_id, "limit": 10})
                ids = [row["id"] for row in result.get("citations", [])]
                citation_ids.extend(ids)
                analysis.update(target_total=result.get("total"), distinct_targets=result.get("distinct_targets"))
                if paths:
                    if not ids or analysis["target_total"] is None:
                        raise WorkflowError("当前版本缺少靶点路径计数凭据。")
                    analysis["path_count_id"] = ids[0]
            elif intent.targets:
                summary = self._call(state, audits, "summarize_herb_targets",
                                     {"herb_id": herb_id, "limit": 20, **intent.target_filters()})
                ids = [row["id"] for row in summary.get("citations", [])]
                if not ids or "distinct_targets" not in summary:
                    raise WorkflowError("当前版本缺少指定筛选条件的靶点统计凭据。")
                analysis.update({key: summary[key] for key in
                                 ("total", "distinct_targets", "distinct_sources", "items", "sources")})
                analysis.update(target_total=summary["total"], citation_ids=ids)
                citation_ids.extend(ids)
            state["entity_analysis"][herb_id] = analysis
            state["entity_citations"][herb_id] = list(dict.fromkeys(citation_ids))
        if include_common:
            common = self._call(state, audits, "compare_many_herbs", {"herb_ids": list(entities), "limit": 20})
            if not common.get("citations"):
                raise WorkflowError("当前版本缺少共同成分计数凭据。")
            state["common_compounds"] = {
                key: common[key] for key in ("items", "total", "truncated", "read_context") if key in common
            }
            state["common_compounds"]["citation_ids"] = [row["id"] for row in common["citations"]]

    @staticmethod
    def _review_hash(state, gate):
        material = (
            {
                "question": state["question"],
                "entities": state["entities"],
                "evidence": state["evidence"],
                "entity_citations": state["entity_citations"],
            }
            if gate == "scope"
            else state["report"]
        )
        if gate == "scope" and "query_scope" in state:
            material.update(query_scope=state["query_scope"], entity_analysis=state["entity_analysis"],
                            common_compounds=state.get("common_compounds"))
        approval = {"material": material, "release_id": state["release_id"], "read_context": state["read_context"]}
        if state.get("include_reviewed_text"):
            appendix = state["reviewed_text"] if gate == "scope" else state["report"]["reviewed_text"]
            ids = set(appendix["citation_ids"])
            approval.update(
                text_release_id=state["text_release_id"],
                reviewed_text=appendix,
                excerpts=[item for item in state["evidence"] if item["id"] in ids],
            )
        if state.get("draft_generation"):
            approval.update(
                draft_generation=state["draft_generation"], draft_candidate_ids=state["draft_candidate_ids"]
            )
        return _digest(approval)

    def _checked_approval(self, state, gate):
        approval = state.get(f"{gate}_approval")
        if (
            not approval
            or approval["decision"] != "approved"
            or approval["release_id"] != state["release_id"]
            or approval["content_hash"] != self._review_hash(state, gate)
        ):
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
        approval = {
            "run_id": run_id,
            "gate": gate,
            "decision": decision,
            "content_hash": content_hash,
            "release_id": before["release_id"],
            "reviewer": reviewer.strip(),
        }
        state = {**before, f"{gate}_approval": approval}
        if reason is not None:
            state["rejection_reason"] = reason[:500]
        return self._save(before, state, "rejected" if reason is not None else f"approved_{gate}", approval=approval)

    def approve_scope(self, run_id: str, *, reviewer: str, content_hash: str) -> dict[str, Any]:
        return self._decide(run_id, "scope", reviewer=reviewer, content_hash=content_hash)

    def reject_scope(self, run_id: str, *, reviewer: str, content_hash: str, reason: str) -> dict[str, Any]:
        return self.reject(run_id, gate="scope", reviewer=reviewer, content_hash=content_hash, reason=reason)

    def reject(
        self, run_id: str, *, gate: Literal["scope", "final"], reviewer: str, content_hash: str, reason: str
    ) -> dict[str, Any]:
        if not reason.strip() or len(reason) > 500:
            raise WorkflowError("invalid rejection reason")
        return self._decide(run_id, gate, reviewer=reviewer, content_hash=content_hash, reason=reason.strip())

    def _generate(self, before, state, required_approval):
        limitations = ["数据库关联不代表临床疗效或因果机制。"]
        drafting = state.get("draft_generation")
        if drafting:
            excerpts = report_draft.candidates(state)
            if list(excerpts) != state["draft_candidate_ids"]:
                raise WorkflowConflict("Approved draft candidates changed")
            try:
                adapter = report_draft.configured_adapter()
                if report_draft.binding(adapter) != drafting:
                    raise report_draft.DraftUnavailable("Report draft configuration changed")
                self.store.require_report_approval(before, required_approval)
                claims = report_draft.select(adapter, state["question"], excerpts)
            except AuditConflict as exc:
                raise WorkflowConflict(str(exc)) from exc
            except report_draft.DraftTransient:
                raise
            except (report_draft.DraftUnavailable, report_draft.DraftRejected) as exc:
                state["error"] = (
                    "draft_provider_unavailable" if isinstance(exc, report_draft.DraftUnavailable) else str(exc)
                )
                return self._save(before, state, "failed", required_approval=required_approval)
            limitations.append("模型仅选择已审核原文；摘录不代表平台结论或临床建议。")
        else:
            claims = [
                {
                    "text": f"当前发布范围收录药材 {entity.get('name', entity.get('id'))}（{entity.get('id')}）。",
                    "citation_ids": state["entity_citations"].get(entity["id"], [])[:1],
                }
                for entity in state.get("entities", [])
            ]
            # Deterministic reports include the same bounded aggregation used
            # by the analysis tools. Each statement cites its immutable query
            # receipt so the numbers remain tied to the pinned release.
            for entity in state.get("entities", []):
                analysis = state.get("entity_analysis", {}).get(entity["id"], {})
                name = entity.get("name", entity["id"])
                if analysis.get("compound_count_id"):
                    claims.append({
                        "text": analysis.get("compound_overview") or f"{name}收录 {analysis['compound_total']} 条药材—成分关系。",
                        "citation_ids": [analysis["compound_count_id"]],
                    })
                    for record in analysis["compound_records"]:
                        claims.append({
                            "text": f"{name}的成分包括 {record['name']}。",
                            "citation_ids": [record["citation_id"]],
                        })
                    if analysis["compound_total"] > len(analysis["compound_records"]):
                        limitations.append(f"{name}仅列出本页成分，完整清单请在药材页继续翻页。")
                if analysis.get("path_count_id"):
                    claims.append({
                        "text": f"{name}涉及 {analysis['target_total']} 条靶点关联路径。",
                        "citation_ids": [analysis["path_count_id"]],
                    })
                if analysis.get("citation_ids") and analysis.get("distinct_targets") is not None:
                    claims.append({
                        "text": describe_targets(name, analysis, state.get("query_scope", {}).get("target_filters", {})),
                        "citation_ids": analysis["citation_ids"][:1],
                    })
            common = state.get("common_compounds", {})
            if common.get("citation_ids") and common.get("total") is not None:
                names = "与".join(entity.get("name", entity["id"]) for entity in state.get("entities", []))
                items = "、".join(f"{row['id']} {row.get('name') or ''}"[:140] for row in common.get("items", []))
                claims.append({
                    "text": f"{names}共有 {common['total']} 个共同成分。" + (f"本页包括 {items}。" if items else ""),
                    "citation_ids": common["citation_ids"][:1],
                })
        payload = {"claims": claims, "limitations": limitations}
        if self.report_engine(state) == "temporal":
            state["draft_payload"] = payload
            return self._save(before, state, "drafting_validation", required_approval=required_approval)
        return self._validate_draft(before, state, required_approval, payload=payload)

    def _validate_draft(self, before, state, required_approval, *, payload=None):
        if payload is None:
            payload = state.pop("draft_payload")
        drafting = state.get("draft_generation")
        evidence = {item["id"]: item for item in state["evidence"] if isinstance(item, dict) and item.get("id")}
        checked, used, violations = validate_claims(
            payload, evidence, tool_results=[*state.get("trace", []), {"items": state.get("entities", [])}],
            extractive_only=bool(drafting),
        )
        if violations:
            state["error"] = ";".join(violations)
            return self._save(before, state, "failed", required_approval=required_approval)
        state["report"] = {
            "title": "科研证据调研报告",
            "claims": checked,
            "limitations": payload["limitations"],
            "citation_ids": used,
            "release_id": state["release_id"],
            "read_context": state["read_context"],
            "generated_at": time.time(),
        }
        if state.get("query_scope"):
            state["report"]["query_scope"] = state["query_scope"]
        if state.get("entity_analysis"):
            state["report"]["entity_analysis"] = state["entity_analysis"]
        if state.get("common_compounds"):
            state["report"]["common_compounds"] = state["common_compounds"]
        if drafting:
            state["report"].update(title="科研证据摘编", draft_generation=drafting)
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
