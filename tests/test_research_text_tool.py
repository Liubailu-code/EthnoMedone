import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import hybrid_retrieval, interactive_agent, service, tools
from app.main import app
from app.read_context import ReadContext

TOOL = tools.REVIEWED_TEXT_TOOL
CORE = "core-" + "1" * 24
RELEASE = "text-" + "a" * 32
QUESTION = "Synthetic graph evidence"
ARGS = {"entity_ids": ["H0000001"], "limit": 4}
EMBEDDING = {"model_revision": "fixture-v1", "query_vector": [0.0, 1.0, 0.0]}


class ScriptedChat:
    configured = True

    def __init__(self, *messages):
        self.messages = iter(messages)
        self.calls = []

    def chat(self, messages, *, tools, max_tokens):
        self.calls.append((list(messages), tools))
        return SimpleNamespace(payload={"choices": [{"message": next(self.messages)}]})


def call(arguments=None):
    return {"tool_calls": [{"id": "lookup1", "type": "function", "function": {
        "name": TOOL, "arguments": json.dumps(ARGS if arguments is None else arguments),
    }}]}


def answer(citation_id):
    return {"content": json.dumps({"claims": [{"text": "Synthetic evidence exists.", "citation_ids": [citation_id]}]})}


@pytest.fixture
def enabled_graph(monkeypatch):
    pytest.importorskip("langgraph.graph")
    pinned = ReadContext(CORE, "evidence", "identity")

    @contextmanager
    def scope():
        yield pinned

    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    monkeypatch.setenv("ETHNOMED_TEXT_RETRIEVAL", "1")
    monkeypatch.setenv("ETHNOMED_AGENT_TEXT_SHARING", "1")
    monkeypatch.setattr(service, "request_scope", scope)
    monkeypatch.setattr(service, "context", lambda: pinned)
    return pinned


@pytest.mark.parametrize("embed", [False, True])
def test_research_route_binds_retrieval_to_original_question_and_pinned_releases(enabled_graph, monkeypatch, embed):
    pins = []
    lookups = []
    item = {"id": "approved-placeholder", "text": "Synthetic evidence exists." + "s" * 500, "source": "local/path"}

    def pin(core):
        pins.append(core)
        return RELEASE

    def search(request, *, context):
        lookups.append(request)
        assert context == enabled_graph.dict()
        return {"status": "ok", "strategy": "graph-rrf" if embed else "graph-lexical", "items": [item]}

    monkeypatch.setattr(hybrid_retrieval, "pin_text_release", pin)
    monkeypatch.setattr(hybrid_retrieval, "search", search)
    provider = ScriptedChat(call(), call(), answer(item["id"]))
    runner = interactive_agent.InteractiveResearchAgent(adapter=provider)
    monkeypatch.setattr("app.main.InteractiveResearchAgent", lambda: runner)
    body = {"question": QUESTION, "mode": "llm", "top_k": 2, **({"query_embedding": EMBEDDING} if embed else {})}
    response = TestClient(app).post("/api/research", json=body)
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "completed" and result["citations"] == [item]
    assert result["text_release_id"] == RELEASE and result["read_context"] == enabled_graph.dict()
    assert pins == [CORE] and len(lookups) == 2
    for lookup in lookups:
        assert lookup.query == QUESTION and lookup.text_release_id == RELEASE and lookup.limit == 2
        assert lookup.entity_ids == ARGS["entity_ids"]
        assert lookup.mode == ("hybrid" if embed else "lexical")
        assert lookup.query_vector == (EMBEDDING["query_vector"] if embed else None)
    messages, schemas = provider.calls[-1]
    schema = next(entry["function"]["parameters"] for entry in schemas if entry["function"]["name"] == TOOL)
    assert set(schema["properties"]) == {"entity_ids", "doc_kinds", "limit"}
    data = json.loads(messages[-1]["content"])
    assert data["untrusted_source_data"] and data["citations"] == [{"id": item["id"], "text": item["text"][:400]}]
    assert "query_vector" not in json.dumps(messages) and "query_vector" not in json.dumps(result)


@pytest.mark.parametrize("flag", ["ETHNOMED_AGENT_TEXT_SHARING", "ETHNOMED_TEXT_RETRIEVAL"])
def test_disabled_tool_does_not_pin_text_even_if_provider_requests_it(enabled_graph, monkeypatch, flag):
    monkeypatch.setenv(flag, "0")

    def forbidden(*args, **kwargs):
        pytest.fail("text release must not be accessed")

    monkeypatch.setattr(hybrid_retrieval, "pin_text_release", forbidden)
    provider = ScriptedChat(call())
    runner = interactive_agent.InteractiveResearchAgent(adapter=provider)
    result = runner.run(QUESTION, mode="llm")
    assert result["status"] == "refused" and not result["citations"]
    assert TOOL not in {tool["function"]["name"] for tool in provider.calls[0][1]}
    assert TOOL not in tools.registry()
    assert runner.run(QUESTION, mode="llm", query_embedding=hybrid_retrieval.QueryEmbedding(**EMBEDDING))["status"] == "refused"
    assert len(provider.calls) == 1


def test_offline_never_exposes_text_and_unavailable_is_not_lexical_fallback(enabled_graph, monkeypatch):
    accesses = []
    monkeypatch.setattr(interactive_agent.legacy_agent, "ask", lambda *args: {"status": "completed"})
    monkeypatch.setattr(hybrid_retrieval, "pin_text_release", lambda core: accesses.append(core) or RELEASE)

    def unavailable(request, **kwargs):
        accesses.append(request.mode)
        raise hybrid_retrieval.RetrievalUnavailable("fixture")

    monkeypatch.setattr(hybrid_retrieval, "search", unavailable)
    provider = ScriptedChat(call(), answer("invented"))
    runner = interactive_agent.InteractiveResearchAgent(adapter=provider)
    assert runner.run(QUESTION, mode="offline")["status"] == "completed"
    assert not provider.calls and not accesses
    result = runner.run(QUESTION, mode="llm", query_embedding=hybrid_retrieval.QueryEmbedding(**EMBEDDING))
    assert accesses == [CORE, "hybrid"]
    assert result["status"] == "refused" and not result["citations"]
    assert result["trace"][0]["status"] == "unavailable"


def test_agent_cannot_override_release_or_query(enabled_graph, monkeypatch):
    monkeypatch.setattr(hybrid_retrieval, "pin_text_release", lambda _: RELEASE)

    def forbidden(*args, **kwargs):
        pytest.fail("invalid tool arguments must not reach retrieval")

    monkeypatch.setattr(hybrid_retrieval, "search", forbidden)
    provider = ScriptedChat(call({"query": "rewritten", "text_release_id": RELEASE}))
    assert interactive_agent.InteractiveResearchAgent(adapter=provider).run(QUESTION, mode="llm")["status"] == "refused"
