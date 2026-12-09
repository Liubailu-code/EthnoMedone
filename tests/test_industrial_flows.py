from __future__ import annotations

import json
from contextlib import nullcontext

import httpx
import pytest

from app.audit import AuditStore
from app.guards import inspect_input, validate_claims
from app.model_adapter import BudgetExceeded, CircuitOpen, ModelAdapter, ModelConfig, ModelAdapterError
from app.workflows import IngestionWorkflow, ResearchReportWorkflow


def test_guards_reject_clinical_and_validate_citations():
    decision = inspect_input("请告诉我黄芩怎么吃以及剂量")
    assert not decision.allowed and decision.category == "clinical"
    pool = {"doc:1": {"id": "doc:1", "text": "当前快照中收录 2 条关系。"}}
    claims, used, violations = validate_claims(
        {"claims": [{"text": "当前快照中收录 2 条关系。", "citation_ids": ["doc:1"]}]}, pool
    )
    assert claims and used == ["doc:1"] and not violations
    _, _, violations = validate_claims(
        {"claims": [{"text": "当前快照中收录 3 条关系。", "citation_ids": ["doc:1"]}]}, pool
    )
    assert "numeric_mismatch" in violations


@pytest.mark.parametrize("claim", ["Measurement > 7 nM", "Measurement <= 7 nM", "Measurement < 9 nM"])
def test_comparison_requires_the_cited_operator_value_and_unit(claim):
    pool = {"doc:1": {"text": "Measurement < 7 nM. Unrelated measurement > 9 nM."}}
    payload = {"claims": [{"text": claim, "citation_ids": ["doc:1"]}]}
    checked, used, errors = validate_claims(payload, pool)
    assert not checked and not used and "comparison_symbol_mismatch" in errors
    payload["claims"][0]["text"] = "Measurement < 7 nM"
    checked, used, errors = validate_claims(payload, pool)
    assert checked and used == ["doc:1"] and not errors


def test_model_adapter_requires_explicit_configuration():
    adapter = ModelAdapter(ModelConfig())
    assert not adapter.configured
    try:
        adapter.chat([{"role": "user", "content": "x"}])
    except ModelAdapterError:
        pass
    else:
        raise AssertionError("unconfigured adapter must not silently degrade")
    assert ModelAdapter.degraded("chat", "offline").degraded


def test_model_adapter_retries_and_records_usage():
    class FakeClient:
        def __init__(self):
            self.calls = 0

        def post(self, url, headers, json):
            self.calls += 1
            request = httpx.Request("POST", url)
            if self.calls == 1:
                return httpx.Response(500, request=request)
            return httpx.Response(200, request=request, json={"choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 6}})

    fake = FakeClient()
    adapter = ModelAdapter(ModelConfig(base_url="https://example.test/v1", model="demo", api_key="secret", max_retries=1), client=fake)
    result = adapter.chat([{"role": "user", "content": "x"}])
    assert fake.calls == 2 and result.output_tokens == 6


def test_model_adapter_concurrency_wait_has_a_timeout():
    class NeverCalled:
        def post(self, *args, **kwargs):
            raise AssertionError("the request must not start while the semaphore is held")

    adapter = ModelAdapter(ModelConfig(
        base_url="https://example.test/v1", model="demo", api_key="secret",
        timeout_seconds=0.01, max_concurrency=1,
    ), client=NeverCalled())
    assert adapter._semaphore.acquire()
    try:
        try:
            adapter.chat([{"role": "user", "content": "x"}])
        except BudgetExceeded as exc:
            assert "concurrency" in str(exc)
        else:
            raise AssertionError("a saturated concurrency budget must time out")
    finally:
        adapter._semaphore.release()


def test_model_adapter_circuit_opens_after_retryable_failures():
    class AlwaysUnavailable:
        def __init__(self):
            self.calls = 0

        def post(self, url, headers, json):
            self.calls += 1
            request = httpx.Request("POST", url)
            return httpx.Response(503, request=request)

    fake = AlwaysUnavailable()
    adapter = ModelAdapter(ModelConfig(
        base_url="https://example.test/v1", model="demo", api_key="secret",
        max_retries=0, circuit_failures=2, circuit_cooldown_seconds=60,
    ), client=fake)
    for _ in range(2):
        try:
            adapter.chat([{"role": "user", "content": "x"}])
        except ModelAdapterError:
            pass
    try:
        adapter.chat([{"role": "user", "content": "x"}])
    except CircuitOpen:
        pass
    else:
        raise AssertionError("the circuit must reject requests after its failure threshold")
    assert fake.calls == 2


def test_model_adapter_cost_budget_is_hard_and_does_not_record_overage():
    class ExpensiveResponse:
        def post(self, url, headers, json):
            request = httpx.Request("POST", url)
            return httpx.Response(200, request=request, json={
                "choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 6},
            })

    adapter = ModelAdapter(ModelConfig(
        base_url="https://example.test/v1", model="demo", api_key="secret",
        max_cost_usd=0.005, input_cost_per_1k=1.0, output_cost_per_1k=1.0,
    ), client=ExpensiveResponse())
    try:
        adapter.chat([{"role": "user", "content": "x"}])
    except BudgetExceeded as exc:
        assert "cost" in str(exc)
    else:
        raise AssertionError("an over-budget response must be rejected")
    assert adapter.total_cost_usd == 0


def test_report_workflow_is_idempotent_and_two_gate(monkeypatch, tmp_path):
    from app import service, tools

    monkeypatch.setenv("ETHNOMED_BACKEND", "sqlite-baseline")
    monkeypatch.setattr(service, "request_scope", lambda *args, **kwargs: nullcontext())

    def execute(name, arguments):
        if name == "search_herbs":
            return {"items": [{"id": "H0000001", "name": "黄芩"}], "resolution": "unique_exact", "citations": []}
        if name == "get_compounds":
            return {"herb": {"id": "H0000001", "name": "黄芩"}, "citations": [{"id": "doc:compound", "text": "黄芩关联成分记录。"}]}
        if name == "get_targets":
            return {"items": [], "citations": []}
        raise AssertionError(name)

    monkeypatch.setattr(tools, "execute", execute)
    store = AuditStore(tmp_path / "audit.sqlite")
    workflow = ResearchReportWorkflow(store)
    first = workflow.start("黄芩的科研证据", subjects=["黄芩"], operation_key="demo")
    second = workflow.start("不同问题", subjects=["黄连"], operation_key="demo")
    assert first["run_id"] == second["run_id"]
    state = workflow.advance(first["run_id"], clarification=["黄芩"])
    assert state["status"] == "gathering"
    state = workflow.advance(first["run_id"])
    assert state["status"] == "waiting_scope_review"
    state = workflow.approve_scope(first["run_id"], reviewer="reviewer", content_hash=state["scope_hash"])
    assert state["status"] == "approved_scope"
    state = workflow.advance(first["run_id"])
    assert state["status"] == "waiting_final_review"
    state = workflow.approve_final(first["run_id"], reviewer="reviewer", content_hash=state["report_hash"])
    assert state["status"] == "approved_final"
    assert workflow.advance(first["run_id"])["status"] == "completed"
    assert len(store.replay_events(first["run_id"])) >= 5


def test_ingestion_chunking_and_duplicate_stage(tmp_path):
    source = tmp_path / "sample.md"
    source.write_text("# 标题\n正文内容\n## 章节\n第二段", encoding="utf-8")
    store = AuditStore(tmp_path / "audit.sqlite")
    workflow = IngestionWorkflow(store)
    first = workflow.stage(source)
    second = workflow.stage(source)
    assert first["run_id"] == second["run_id"]
    assert first["status"] == "waiting_review" and first["chunks"]
    approved = workflow.approve(first["run_id"], reviewer="reviewer")
    assert approved["status"] == "ready_to_publish"
