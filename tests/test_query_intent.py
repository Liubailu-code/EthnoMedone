"""Offline answers and deterministic reports must use the same query semantics."""

from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from app import agent, main, service, tools
from app.access import ResearchLimiter
from app.audit import AuditStore
from app.graph_analysis import TargetSummaryArgs
from app.read_context import ReadContext
from app.report_workflow import ResearchReportWorkflow, WorkflowError

HERB = "H0000001"
PINNED = ReadContext("core2", "evidence2", "identity2")
THRESHOLD = "H0000001的 IC50 精确值不超过20 nM 时有几个关联靶点？"


@pytest.fixture
def graph_tools(monkeypatch, tmp_path):
    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    monkeypatch.setenv("ETHNOMED_AUDIT_DB", str(tmp_path / "audit.sqlite"))
    monkeypatch.delenv("ETHNOMED_AUDIT_DATABASE_URL", raising=False)
    monkeypatch.setattr(agent, "persist", lambda result: None)

    @contextmanager
    def scope(context=None):
        pinned = ReadContext(**context) if context else ReadContext("core1", "evidence1", "identity1")
        token = service._current.set(pinned)
        try:
            yield pinned
        finally:
            service._current.reset(token)

    def execute(tool, args):
        ctx = service.context().dict()
        if tool == "search_herbs":
            query = tools.QueryArgs(**args).query
            if query not in (HERB, "合成甲药", "H0000002"):
                return {"resolution": "no_match", "items": []}
            item = {"id": HERB if query == "合成甲药" else query, "name": "合成甲药"}
            return {"resolution": "unique_exact", "items": [item]}
        if tool == "get_compounds":
            result = {"total": 1, "items": [{"item": {"id": "C0000001", "name": "合成甲素"}, "relation_id": "hc1"}],
                      "read_context": ctx, "release_id": ctx["core_release_id"]}
            result["citations"] = [service.receipt("compounds", args, result),
                                   {"id": "g:sample", "text": "合成甲药 → 合成甲素", "record": {"assertion_id": "hc1"}}]
            return result
        if tool == "get_targets":
            return {"total": 2, "distinct_targets": 2, "items": []}
        if tool == "summarize_herb_targets":
            filters = TargetSummaryArgs(**args)
            # Only one exact observation (=25). A separate <20 observation is not exact.
            count = 2 if filters.max_exact_value_nm is None else int(filters.max_exact_value_nm >= 25)
            if filters.source not in ("", "TEST") or filters.activity_type not in ("", "IC50"):
                count = 0
            result = {"total": count, "distinct_targets": count, "distinct_sources": int(bool(count)),
                      "items": [{"id": "T0000001", "name": "合成靶点"}] if count else [],
                      "sources": [], "read_context": ctx}
            return {**result, "citations": [tools._analysis_receipt(tool, filters, result)]}
        if tool in ("compare_herbs", "compare_many_herbs", "search_evidence"):
            return {"total": 2 if ctx == PINNED.dict() else 1, "items": [], "citations": []}
        pytest.fail(tool)

    monkeypatch.setattr(service, "request_scope", scope)
    monkeypatch.setattr(tools, "execute", execute)


@pytest.mark.parametrize(("question", "filters", "count"), [
    ("H0000001有哪些IC50精确值不超过20 nM的靶点？", {"activity_type": "IC50", "max_exact_value_nm": 20}, 0),
    (THRESHOLD, {"activity_type": "IC50", "max_exact_value_nm": 20}, 0),
    ("合成甲药的IC50精确值 ≤ 25 nM时有几个靶点？", {"activity_type": "IC50", "max_exact_value_nm": 25}, 1),
    ("H0000001有哪些来源为OTHER的靶点？", {"source": "OTHER"}, 0),
    ("H0000001有哪些KD靶点？", {"activity_type": "KD"}, 0),
    ("H0000001有哪些不同靶点？", {}, 2),
    ("H0000001共有几个靶点？", {}, 2),
    ("H0000001有哪些来源为TEST且IC50精确值不高于25 nM的靶点？",
     {"source": "TEST", "activity_type": "IC50", "max_exact_value_nm": 25}, 1),
])
def test_offline_summary(graph_tools, question, filters, count):
    answer = agent.ask(question)
    assert answer["status"] == "completed"
    step = answer["trace"][-1]
    assert step["tool"] == "summarize_herb_targets"
    assert step["detail"]["arguments"] == {"herb_id": HERB, "limit": 6, **filters}
    assert f"{count} 个靶点" in answer["answer"]
    assert answer["citations"][0]["id"].startswith("a:")


@pytest.mark.parametrize("question", [
    "H0000001和H0000002有哪些共同靶点？", "H0000001的数据来源是什么？", "合成甲药的来源是什么？",
    "H0000001有哪些IC50 <20 nM的靶点？", "H0000001有哪些IC50精确值不超过20 μM的靶点？",
    "H0000001有哪些精确值不超过20 nM的靶点？", "H0000001有哪些IC50或KD的靶点？",
    "H0000001有哪些来源为TEST或OTHER的靶点？", "H0000001有哪些非IC50靶点？",
    "H0000001有哪些来源为TEST的成分？", "H0000001有哪些IC50精确值不超过0 nM的靶点？",
])
def test_unsupported_scope_cannot_fall_back_to_another_relation(graph_tools, question):
    result = agent.ask(question)
    assert result["status"] == "needs_clarification"
    assert not result["trace"]
    with pytest.raises(WorkflowError):
        ResearchReportWorkflow().start(question, subjects=[HERB])


@pytest.mark.parametrize("route", ["/api/ask", "/api/research"])
def test_ask_context_and_entity_limit(graph_tools, route, monkeypatch):
    monkeypatch.setattr(main.app.state, "audit_store", AuditStore.from_env(), raising=False)
    monkeypatch.setattr(main.app.state, "research_agent", main.InteractiveResearchAgent(), raising=False)
    monkeypatch.setattr(main.app.state, "research_limiter", ResearchLimiter(), raising=False)
    client = TestClient(main.app, client=("127.0.0.1", 50000))
    result = client.post(route, params=PINNED.dict(), json={"question": "H0000001和H0000002有哪些共同成分？"})
    assert result.status_code == 200
    assert result.json()["read_context"] == PINNED.dict()
    assert "2 个共同成分" in result.json()["answer"]
    long_query = client.post(route, json={"question": "A" * 301 + "有哪些成分？"})
    assert long_query.status_code == 200
    assert long_query.json()["status"] == "needs_clarification"
    assert "300" in long_query.json()["answer"]


@pytest.mark.parametrize("question", [THRESHOLD, "合成甲药有哪些成分？"])
def test_report_answers_requested_relation_with_evidence(graph_tools, question):
    workflow = ResearchReportWorkflow()
    run_id = workflow.start(question, subjects=[HERB])["run_id"]
    workflow.advance(run_id)
    scope = workflow.advance(run_id)
    assert scope["status"] == "waiting_scope_review"
    workflow.approve_scope(run_id, reviewer="scope", content_hash=scope["scope_hash"])
    draft = workflow.advance(run_id)
    assert draft["status"] == "waiting_final_review", draft.get("error")
    workflow.approve_final(run_id, reviewer="final", content_hash=draft["report_hash"])
    report = workflow.advance(run_id)["report"]
    text = " ".join(claim["text"] for claim in report["claims"])
    if question == THRESHOLD:
        assert "IC50" in text and "不超过 20 nM" in text and "0 个靶点" in text
        assert report["entity_analysis"][HERB]["target_total"] == 0
        assert not any(row["tool"] == "get_targets" for row in scope["trace"])
    else:
        assert "合成甲素" in text and "1 条药材—成分关系" in text
        assert "g:sample" in report["citation_ids"]


@pytest.mark.parametrize("question", ["H0000002有哪些成分？", "合成乙药有哪些成分？"])
def test_report_cannot_change_explicit_subject(graph_tools, question):
    workflow = ResearchReportWorkflow()
    run_id = workflow.start(question, subjects=[HERB])["run_id"]
    workflow.advance(run_id)
    scope = workflow.advance(run_id)
    assert scope["status"] == "failed" and "主体" in scope["error"]


def test_filtered_approval_binds_scope_and_results(graph_tools):
    workflow = ResearchReportWorkflow()
    run_id = workflow.start(THRESHOLD, subjects=[HERB])["run_id"]
    workflow.advance(run_id)
    scope = workflow.advance(run_id)
    assert scope["query_scope"]["target_filters"] == {"activity_type": "IC50", "max_exact_value_nm": 20}
    scope["entity_analysis"][HERB]["distinct_targets"] = 100
    assert workflow._review_hash(scope, "scope") != scope["scope_hash"]


def test_sqlite_cannot_drop_filters(monkeypatch):
    monkeypatch.setenv("ETHNOMED_BACKEND", "sqlite-baseline")
    result = agent.ask(THRESHOLD, persist_run=False)
    assert result["status"] == "needs_clarification" and not result["trace"]
