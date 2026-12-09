import pytest

from app import graph, service, tools

_CONTEXT = {"core_release_id": "fixed-core", "evidence_release_id": "fixed-evidence",
            "identity_release_id": "fixed-identity"}


def _page(**changes):
    return {"items": [], "read_context": _CONTEXT, "release_id": _CONTEXT["core_release_id"],
            "total": 0, "truncated": False, "next_cursor": None, **changes}


def test_compound_tool_reuses_one_page_and_pins_the_herb_version(monkeypatch):
    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    calls = []

    def read(name, *, context, **args):
        calls.append((name, context, args))
        return (_page(items=[{"item": {"id": "H0000001", "name": "Fixture"}}])
                if name == "herb" else _page())

    monkeypatch.setattr(graph, "read", read)
    result = tools.execute("get_compounds", {"herb_id": "H0000001", "limit": 4})
    assert calls == [("herb", None, {"herb_id": "H0000001", "limit": 1}),
                     ("compounds", _CONTEXT, {"herb_id": "H0000001", "limit": 4})]
    assert result["herb"] == service.herb_detail({"id": "H0000001", "name": "Fixture"}, result)
    assert result["citations"][0]["source_version"] == _CONTEXT["core_release_id"]


def test_compare_uses_batched_existence_query_and_keeps_empty_result(monkeypatch):
    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    args = {"first_id": "H0000001", "second_id": "H0000002", "limit": 4}
    calls = []
    known = [{"id": args["first_id"]}, {"id": args["second_id"]}]

    def read(name, *, context, **parameters):
        calls.append((name, context, parameters))
        return _page(items=known) if name == "herb_ids" else _page()

    monkeypatch.setattr(graph, "read", read)
    out = tools.execute("compare_herbs", args)
    assert calls == [("herb_ids", None, {"ids": [args["first_id"], args["second_id"]], "limit": 2}),
                     ("compare", _CONTEXT, args)]
    assert out["total"] == 0 and out["citations"]
    calls.clear()
    known.pop()
    with pytest.raises(ValueError):
        tools.execute("compare_herbs", args)
    assert [call[0] for call in calls] == ["herb_ids"]
    calls.clear()
    with pytest.raises(ValueError):
        tools.execute("compare_herbs", {**args, "second_id": args["first_id"]})
    assert not calls


def test_compounds_unknown_herb_stops_at_lookup(monkeypatch):
    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    calls = []

    def read(name, **_):
        calls.append(name)
        return _page()

    monkeypatch.setattr(graph, "read", read)
    assert tools.execute("get_compounds", {"herb_id": "H9999999"}) == {"error": "unknown_herb", "citations": []}
    assert calls == ["herb"]
