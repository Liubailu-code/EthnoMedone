from contextlib import contextmanager
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import interactive_agent, service, tools
from app.main import app
from app.model_adapter import ModelAdapterError
from app.read_context import ReadContext


class Provider:
    configured = True

    def __init__(self, *messages):
        self.messages = iter(messages)
        self.calls = 0

    def chat(self, messages, **kwargs):
        self.calls += 1
        message = next(self.messages)
        if isinstance(message, Exception):
            raise message
        return SimpleNamespace(payload={"choices": [{"message": message}]})


def call(name, args, id="1"):
    return {"id": id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def final(citation="fixture", **extra):
    return {"content": json.dumps({"claims": [{"text": "Fixture record.", "citation_ids": [citation]}], **extra})}


@pytest.fixture
def pinned_graph(monkeypatch):
    pytest.importorskip("langgraph.graph")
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


def test_multi_hop_graph_uses_one_context_and_returns_only_validated_output(monkeypatch, pinned_graph):
    pinned, selections = pinned_graph
    seen = []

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
                        final(limitations=["Unvalidated provider output"]))
    runner = interactive_agent.InteractiveResearchAgent(adapter=provider)
    monkeypatch.setattr("app.main.InteractiveResearchAgent", lambda: runner)
    response = TestClient(app).post("/api/research", params=pinned.dict(), json={"question": "Find fixture", "mode": "llm"})
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "completed" and result["engine"] == "langgraph"
    assert result["answer"] == "Fixture record. [1]" and result["citations"][0]["id"] == "fixture"
    assert "Unvalidated" not in json.dumps(result)
    assert seen == ["resolve_entity", "get_compounds"] and selections == [pinned.dict()]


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

    def ask(*args):
        assert service.context() == pinned
        return {"status": "completed", "answer": "Offline", "read_context": pinned.dict()}

    monkeypatch.setattr(interactive_agent.legacy_agent, "ask", ask)
    provider = Provider(ModelAdapterError("provider details"))
    result = interactive_agent.InteractiveResearchAgent(adapter=provider).run("Find fixture", mode="auto")
    assert result["engine"] == "deterministic" and result["degraded"] and result["answer"] == "Offline"
    assert selections == [None] and "provider details" not in json.dumps(result)
