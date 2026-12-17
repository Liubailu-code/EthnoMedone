from contextlib import contextmanager
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.access import ResearchLimiter
from app import interactive_agent, service, tools
from app.main import app
from app.model_adapter import ModelAdapterError
from app.read_context import ReadContext


class Provider:
    configured = True

    def __init__(self, *messages):
        self.messages = iter(messages)
        self.calls = 0
        self.config = SimpleNamespace(input_cost_per_1k=1, output_cost_per_1k=1)

    def chat(self, messages, **kwargs):
        self.calls += 1
        message = next(self.messages)
        if isinstance(message, Exception):
            raise message
        return SimpleNamespace(payload={"choices": [{"message": message}]}, input_tokens=11, output_tokens=3, cost_usd=0.014)


def call(name, args, id="1"):
    return {"id": id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def final(citation="fixture", **extra):
    return {"content": json.dumps({"claims": [{"text": "Fixture record.", "citation_ids": [citation]}], **extra})}


def test_explicit_text_release_is_validated_before_provider_call(monkeypatch, pinned_graph):
    from app import hybrid_retrieval
    from app.read_context import InvalidContext

    pinned, _ = pinned_graph
    requested = "text-" + "1" * 32
    provider = Provider(final())
    agent = interactive_agent.InteractiveResearchAgent(adapter=provider)
    with pytest.raises(InvalidContext, match="reviewed text sharing"):
        agent.run("Find fixture", mode="llm", text_release_id=requested)
    monkeypatch.setenv("ETHNOMED_TEXT_RETRIEVAL", "1")
    monkeypatch.setenv("ETHNOMED_AGENT_TEXT_SHARING", "1")
    seen = []

    def missing(core, release):
        seen.append((core, release))
        raise InvalidContext("unpublished text release")

    monkeypatch.setattr(hybrid_retrieval, "pin_text_release", missing)
    with pytest.raises(InvalidContext, match="unpublished"):
        agent.run("Find fixture", mode="llm", text_release_id=requested)
    assert seen == [(pinned.core_release_id, requested)] and not provider.calls

    def fake_lookup(core, release):
        assert (core, release) == (pinned.core_release_id, requested)
        return requested

    monkeypatch.setattr(hybrid_retrieval, "pin_text_release", fake_lookup)
    result = agent.run("Find fixture", mode="llm", text_release_id=requested)
    assert result["text_release_id"] == requested and provider.calls == 1


@pytest.fixture
def pinned_graph(monkeypatch):
    pytest.importorskip("pydantic_ai")
    monkeypatch.setenv("ETHNOMED_RESEARCH_ENGINE", "pydanticai")
    pinned = ReadContext("fixed-core", "fixed-evidence", "fixed-identity")
    selections = []

    @contextmanager
    def scope(requested=None):
        selections.append(requested)
        token = service._current.set(pinned)
        try:
            yield pinned
        finally:
            service._current.reset(token)

    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    monkeypatch.delenv("ETHNOMED_AGENT_TEXT_SHARING", raising=False)
    monkeypatch.setattr(service, "request_scope", scope)
    return pinned, selections


def test_multi_hop_graph_uses_one_context_and_returns_only_validated_output(monkeypatch, pinned_graph, tmp_path):
    from app import main
    from app.audit import AuditStore

    pinned, selections = pinned_graph
    seen = []
    audit = AuditStore(tmp_path / "audit.sqlite")
    monkeypatch.setattr(main.app.state, "audit_store", audit, raising=False)

    def execute(name, arguments):
        assert service.context() == pinned
        seen.append(name)
        if name == "resolve_entity":
            return {"resolution": "unique_exact", "items": [{"item": {"id": "H0000001"}}]}
        assert name == "get_compounds"
        return {"citations": [{"id": "fixture", "text": "Fixture record."}]}

    monkeypatch.setattr(tools, "execute", execute)
    provider = Provider({"tool_calls": [call("resolve_entity", {"query": "fixture"})]},
                        {"tool_calls": [call("get_compounds", {"herb_id": "H0000001"})]},
                        final())
    runner = interactive_agent.InteractiveResearchAgent(adapter=provider)
    monkeypatch.setattr(app.state, "research_agent", runner, raising=False)
    monkeypatch.setattr(app.state, "research_limiter", ResearchLimiter(), raising=False)
    response = TestClient(app).post("/api/research", params=pinned.dict(), json={"question": "Find fixture", "mode": "llm"})
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "completed" and result["engine"] == "pydanticai"
    assert result["answer"] == "Fixture record. [1]" and result["citations"][0]["id"] == "fixture"
    assert "Unvalidated" not in json.dumps(result)
    assert seen == ["resolve_entity", "get_compounds"] and selections == [pinned.dict()]
    item = audit.get_run(result["run_id"])
    assert item["workflow"] == "interactive_research" and item["release_id"] == pinned.core_release_id
    state = item["state"]
    assert state["usage"] == {"model_calls": 3, "input_tokens": 33, "output_tokens": 9, "estimated_cost_usd": 0.042}
    assert state["read_context"] == pinned.dict()
    assert [step["tool"] for step in state["tools"]] == seen
    assert "question" not in state and "answer" not in state and "arguments" not in json.dumps(state)


def test_ambiguity_stops_before_remaining_tools_and_model(monkeypatch, pinned_graph):
    def execute(name, args):
        assert name == "resolve_entity"
        return {"resolution": "ambiguous", "items": [{"item": {"id": "H0000001"}}, {"item": {"id": "H0000002"}}]}

    monkeypatch.setattr(tools, "execute", execute)
    provider = Provider({"tool_calls": [call("resolve_entity", {"query": "fixture"}),
                                       call("get_compounds", {"herb_id": "H0000001"}, "2")]})
    result = interactive_agent.InteractiveResearchAgent(adapter=provider).run("Find fixture", mode="llm")
    assert result["status"] == "needs_clarification" and result["clarification_query"] == "fixture"
    assert len(result["candidates"]) == 2 and provider.calls == len(result["trace"]) == 1
    assert not result["citations"]


@pytest.mark.parametrize("mode", ["llm", "auto"])
def test_additional_input_rule_stops_before_graph_or_provider(monkeypatch, mode):
    def unavailable(*args, **kwargs):
        pytest.fail("blocked input must not start retrieval")

    monkeypatch.setattr(service, "request_scope", unavailable)
    provider = Provider()
    result = interactive_agent.InteractiveResearchAgent(adapter=provider).run("Should I drink this before bed?", mode=mode)
    assert result["status"] == "refused" and not result["degraded"]
    assert result["guard"] == {"category": "clinical", "reason": "online_wording_blocked"}
    assert provider.calls == 0


@pytest.mark.parametrize("matches_source", [True, False])
def test_extractive_mode_requires_verbatim_output(monkeypatch, pinned_graph, matches_source):
    monkeypatch.setenv("ETHNOMED_EXTRACTIVE_CHECK", "1")
    source = "The assay did not detect a change."
    monkeypatch.setattr(tools, "execute", lambda *_: {"citations": [{"id": "fixture", "text": source}]})
    claim = source if matches_source else "The assay did detect a change."
    answer = {"content": json.dumps({"claims": [{"text": claim, "citation_ids": ["fixture"]}]})}
    provider = Provider({"tool_calls": [call("get_compounds", {"herb_id": "H0000001"})]}, answer)
    result = interactive_agent.InteractiveResearchAgent(adapter=provider).run("Find fixture", mode="auto")
    if matches_source:
        assert result["status"] == "completed" and result["claims"][0]["text"] == source
    else:
        assert result["status"] == "refused" and not result["degraded"]
        assert not result["citations"] and result["guard"]["reason"] == "non_verbatim_claim"


@pytest.mark.parametrize("scenario", ["round_budget", "tool_budget", "unknown_tool", "unverified"])
def test_agent_stops_without_fallback_on_budget_or_invalid_output(monkeypatch, pinned_graph, scenario):
    def forbidden(*args, **kwargs):
        pytest.fail("No tool execution or offline fallback expected")

    monkeypatch.setattr(tools, "execute", forbidden)
    monkeypatch.setattr(interactive_agent.legacy_agent, "ask", forbidden)
    standard_call = call("resolve_entity", {"query": "fixture"})
    messages = {"round_budget": {"tool_calls": [standard_call]},
                "tool_budget": {"tool_calls": [standard_call, {**standard_call, "id": "2"}]},
                "unknown_tool": {"tool_calls": [call("not_whitelisted", {})]}, "unverified": final()}
    provider = Provider(messages[scenario])
    runner = interactive_agent.InteractiveResearchAgent(adapter=provider, max_rounds=1 if scenario == "round_budget" else 4,
                                                        max_steps=1)
    result = runner.run("Find fixture", mode="auto")
    assert result["status"] == "refused" and not result["degraded"] and not result["citations"]
    assert result["trace"][-1]["tool"] == ("budget_guard" if scenario.endswith("budget") else "generation_guard")


def test_explicit_auto_fallback_reuses_context_without_provider_detail(monkeypatch, pinned_graph):
    pinned, selections = pinned_graph

    def ask(*args, persist_run):
        assert service.context() == pinned
        assert not persist_run
        return {"status": "completed", "answer": "Offline", "read_context": pinned.dict()}

    monkeypatch.setattr(interactive_agent.legacy_agent, "ask", ask)
    provider = Provider(ModelAdapterError("provider details"))
    result = interactive_agent.InteractiveResearchAgent(adapter=provider).run("Find fixture", mode="auto")
    assert result["engine"] == "deterministic" and result["degraded"] and result["answer"] == "Offline"
    assert selections == [None] and "provider details" not in json.dumps(result)


@pytest.mark.parametrize(("response_type", "status"), [
    ("supported", "passed"), ("unsupported", "rejected"), ("uncertain", "rejected"),
    ("malformed", "unavailable"), ("timeout", "unavailable"),
])
def test_independent_judge_checks_only_claim_and_visible_excerpt(monkeypatch, pinned_graph, tmp_path, response_type, status):
    import httpx
    from app import evidence_judge, main
    from app.audit import AuditStore
    from app.model_adapter import ModelAdapter, ModelConfig

    audit = AuditStore(tmp_path / "audit.sqlite")
    monkeypatch.setattr(main.app.state, "audit_store", audit, raising=False)
    monkeypatch.setenv("ETHNOMED_EVIDENCE_JUDGE", "1")
    question = "Search the catalog for a privately named sample."
    excerpt = "The specimen was not present."
    claim = "The specimen was absent."
    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        if response_type == "timeout":
            raise httpx.ReadTimeout("private transport error")
        content = "unexpected private provider message" if response_type == "malformed" else json.dumps({"verdicts": [response_type]})
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}],
                                         "usage": {"prompt_tokens": 5, "completion_tokens": 2}})

    citation = {"id": "private-citation" + "x" * 510, "text": excerpt, "source": "private-locator"}
    monkeypatch.setattr(tools, "execute", lambda *_: {"citations": [citation], "internal": "private-tool-field"})
    provider = Provider({"tool_calls": [call("get_compounds", {"herb_id": "H0000001"})]},
                        {"content": json.dumps({"claims": [{"text": claim, "citation_ids": [citation["id"]]}]})})
    runner = interactive_agent.InteractiveResearchAgent(adapter=provider)
    monkeypatch.setattr(app.state, "research_agent", runner, raising=False)
    monkeypatch.setattr(app.state, "research_limiter", ResearchLimiter(), raising=False)
    monkeypatch.setattr(interactive_agent.legacy_agent, "ask", lambda *a, **k: pytest.fail("must not use offline fallback"))

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        config = ModelConfig(base_url="https://fixture.invalid/v1", api_key="fixture", model="different-judge",
                             input_cost_per_1k=1, output_cost_per_1k=1, max_tokens=160,
                             max_cost_usd=2, window_max_cost_usd=2, max_retries=0)
        monkeypatch.setattr(evidence_judge, "configured_judge", lambda _: ModelAdapter(config, client=client))
        response = TestClient(app).post("/api/research", json={"question": question, "mode": "auto"})
    assert response.status_code == 200
    result = response.json()
    assert not result["degraded"] and result["evidence_check"]["status"] == status
    assert result["status"] == ("completed" if status == "passed" else "refused")
    assert result["citations"] == ([citation] if status == "passed" else [])
    assert result["usage"]["model_calls"] == 3
    if response_type != "timeout":
        assert result["usage"]["input_tokens"] == 27
    body, = sent
    assert "tools" not in body
    assert json.loads(body["messages"][1]["content"]) == {"claims": [{"claim": claim, "excerpts": [excerpt]}]}
    audited = audit.get_run(result["run_id"])["state"]
    assert audited["evidence_check"] == result["evidence_check"]
    assert all(value not in json.dumps(audited) for value in (question, excerpt, claim, citation["id"]))


@pytest.mark.parametrize("case", ["unknown_citation", "unseen_text"])
def test_judge_gets_no_request_for_missing_or_unsent_evidence(monkeypatch, pinned_graph, case):
    from app import evidence_judge

    class NeverCalled:
        def chat(self, *args, **kwargs):
            pytest.fail("invalid evidence must not be sent to the Judge")

    monkeypatch.setenv("ETHNOMED_EVIDENCE_JUDGE", "1")
    monkeypatch.setattr(evidence_judge, "configured_judge", lambda _: NeverCalled())
    monkeypatch.setattr(tools, "execute", lambda *_: {
        "padding": "a" * 13_000, "citations": [{"id": "fixture", "text": "Fixture record."}],
    })
    provider = Provider({"tool_calls": [call("get_compounds", {"herb_id": "H0000001"})]},
                        final("invented" if case == "unknown_citation" else "fixture"))
    result = interactive_agent.InteractiveResearchAgent(adapter=provider).run("Find the fixture", mode="llm")
    assert result["status"] == "refused" and not result["citations"]
    if case == "unseen_text":
        assert result["evidence_check"] == {"status": "insufficient_evidence"}
    else:
        assert "evidence_check" not in result


def test_judge_requires_separate_configuration_and_does_not_affect_offline(monkeypatch, pinned_graph):
    from app.model_adapter import ModelConfig

    monkeypatch.setenv("ETHNOMED_EVIDENCE_JUDGE", "1")
    monkeypatch.setenv("EVIDENCE_JUDGE_MODEL", "same")
    monkeypatch.setenv("EVIDENCE_JUDGE_BASE_URL", "https://other.invalid/v1")
    monkeypatch.setenv("EVIDENCE_JUDGE_API_KEY", "fixture")
    monkeypatch.setattr(interactive_agent.legacy_agent, "ask", lambda *_a, **_k: {"status": "completed"})
    provider = Provider()
    provider.config = ModelConfig(model="same")
    runner = interactive_agent.InteractiveResearchAgent(adapter=provider)
    result = runner.run("Find the fixture", mode="auto")
    assert result["status"] == "refused" and result["guard"]["reason"] == "judge_unavailable"
    assert not result["degraded"] and provider.calls == 0
    assert runner.run("Find the fixture", mode="offline")["status"] == "completed"


@pytest.mark.parametrize("first", [
    final("bad-citation"),
    final(limitations=["unexpected"]),
    {"content": "{invalid JSON"},
    {"content": '{"claims":[{"text":"Fixture count 73.","citation_ids":["fixture"]}]}'},
])
def test_pydanticai_repairs_invalid_output_once(monkeypatch, pinned_graph, first):
    monkeypatch.setattr(tools, "execute", lambda *_: {"citations": [{"id": "fixture", "text": "Fixture record."}]})
    provider = Provider({"tool_calls": [call("get_compounds", {"herb_id": "H0000001"})]}, first, final())
    result = interactive_agent.InteractiveResearchAgent(adapter=provider).run("Find the fixture", mode="llm")
    assert provider.calls == 3
    assert result["status"] == "completed" and result["answer"] == "Fixture record. [1]"
    assert "guard" not in result


@pytest.mark.parametrize("length", [493, 521])
@pytest.mark.parametrize("use_alias", [True, False])
def test_long_receipt_in_model_and_canonical_response(monkeypatch, pinned_graph, length, use_alias):
    name = "summarize_herb_targets"
    context = {"core_release_id": "core-" + "c" * 24, "evidence_release_id": "evidence-v1-" + "e" * 64,
               "identity_release_id": "identity-" + "i" * 32}
    args = {"herb_id": "H0000001", "activity_type": "IC50", "max_exact_value_nm": 20}
    if length == 521:
        args["source"] = "TEST-AGGREGATE-SOURCE"

    def analysis(params, *, context):
        assert params.source == args.get("source", "")
        return {"items": [], "read_context": context, "total": 0,
                "distinct_targets": 0, "distinct_sources": 0, "sources": []}

    schema, _, label = tools._ANALYSES[name]
    monkeypatch.setitem(tools._ANALYSES, name, (schema, analysis, label))
    monkeypatch.setattr(service, "context", lambda: context)
    citation, = tools.execute(name, args)["citations"]
    receipt = citation["id"]
    assert len(receipt) == length and service.get_evidence(receipt) == citation
    aliases = []

    class Echo(Provider):
        def chat(self, messages, **kwargs):
            if self.calls == 1:
                alias = json.loads(messages[-1]["content"])["citations"][0]["id"]
                aliases.append(alias)
                claim = {"text": "H0000001 涉及 0 个靶点。", "citation_ids": [alias if use_alias else receipt]}
                self.messages = iter([{"content": json.dumps({"claims": [claim]})}])
            return super().chat(messages, **kwargs)

    tool_request = {"tool_calls": [call(name, args)]}
    for _ in range(2):
        agent = interactive_agent.InteractiveResearchAgent(adapter=Echo(tool_request))
        result = agent.run("Find the fixture", mode="llm")
        assert result["status"] == "completed"
        assert result["claims"][0]["citation_ids"] == [receipt]
        assert result["citations"][0]["id"] == receipt
    assert len(set(aliases)) == 2 and all(len(value) < 80 for value in aliases)
    replay = Provider(tool_request, final(aliases[0]), final(aliases[0]))
    rejected = interactive_agent.InteractiveResearchAgent(adapter=replay).run("Find the fixture", mode="llm")
    assert rejected["status"] == "refused" and not rejected["citations"]


def test_uncited_tool_count_is_rejected_without_judge(monkeypatch, pinned_graph):
    def execute(name, args):
        if name == "search_evidence":
            return {"citations": [service.METHOD]}
        return {"herb": {"id": "H0000001", "name": "合成甲药"}, "total": 2,
                "citations": [{"id": "q:sample", "text": "合成甲药有 2 个成分。"}]}

    monkeypatch.setattr(tools, "execute", execute)
    answer = {"content": json.dumps({"claims": [{"text": "合成乙药有 2 个成分。", "citation_ids": ["method:identity"]}]})}
    provider = Provider({"tool_calls": [call("search_evidence", {"query": "identity"})]},
                        {"tool_calls": [call("get_compounds", {"herb_id": "H0000001"})]}, answer, answer)
    result = interactive_agent.InteractiveResearchAgent(adapter=provider).run("Find the fixture", mode="llm")
    assert result["status"] == "refused" and not result["citations"]
