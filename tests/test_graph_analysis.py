import os

import pytest
from pydantic import ValidationError

from app import service, tools


@pytest.mark.parametrize(("name", "arguments"), [
    ("compare_many_herbs", {"herb_ids": ["H0000001", "H0000001"]}),
    ("compare_many_herbs", {"herb_ids": ["H0000001", "C0000001"]}),
    ("compare_many_herbs", {"herb_ids": ["H0000001", "H0000002"], "limit": 21}),
    ("summarize_herb_targets", {"herb_id": "H0000001", "max_exact_value_nm": 3}),
    ("summarize_herb_targets", {"herb_id": "H0000001", "activity_type": "IC50", "max_exact_value_nm": float("inf")}),
    ("resolve_entity", {"query": "alpha", "cypher": "not a tool parameter"}),
    ("get_entity_profile", {"entity_type": "Herb", "entity_id": "T0000001"}),
])
def test_analysis_validates_before_graph_access(monkeypatch, name, arguments):
    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    monkeypatch.delenv("NEO4J_PASSWORD", raising=False)
    with pytest.raises(ValidationError):
        tools.execute(name, arguments)


def test_analysis_not_advertised_on_sqlite(monkeypatch):
    monkeypatch.setenv("ETHNOMED_BACKEND", "sqlite-baseline")
    for name in ("compare_many_herbs", "summarize_herb_targets", "resolve_entity", "get_entity_profile"):
        assert name not in tools.registry()


def test_invalid_aggregation_receipt_rejected_before_graph(monkeypatch):
    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    monkeypatch.delenv("NEO4J_PASSWORD", raising=False)
    ctx = {"core_release_id": "test", "evidence_release_id": None, "identity_release_id": None}
    for name, args in [("arbitrary_query", {}), ("summarize_herb_targets", {"herb_id": "H0000001", "limit": 21})]:
        assert service.get_evidence(service.pointer("a", {"name": name, "context": ctx, "arguments": args})) is None


@pytest.mark.skipif(os.getenv("ETHNOMED_GRAPH_TESTS") != "1", reason="Requires isolated synthetic Neo4j")
def test_live_pinned_graph_analyses(monkeypatch, tmp_path):
    from scripts.synthetic_demo import generate, install

    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    fixture = tmp_path / "synthetic"
    v1, v2 = generate(fixture)
    install(fixture)
    herbs = ["H0000001", "H0000002"]
    with service.request_scope(v1):
        assert tools.execute("resolve_entity", {"query": "T0000001", "entity_type": "Target"})["resolution"] == "unique_exact"
        profile = tools.execute("get_entity_profile", {"entity_id": "C0000001", "entity_type": "Compound"})
        assert profile["item"]["id"] == "C0000001" and profile["read_context"] == v1
        intersection = tools.execute("compare_many_herbs", {"herb_ids": herbs, "source": "TEST"})
        assert intersection["total"] == 1 and intersection["items"][0]["id"] == "C0000001"
        assert tools.execute("compare_many_herbs", {"herb_ids": herbs + ["H0000003"]})["total"] == 0
        assert tools.execute("compare_many_herbs", {"herb_ids": herbs, "source": "TES"})["total"] == 0
        assert tools.execute("compare_many_herbs", {"herb_ids": herbs + ["H9999999"]})["missing_herb_ids"] == ["H9999999"]
        summary = tools.execute("summarize_herb_targets", {"herb_id": herbs[0], "source": "TEST", "activity_type": "IC50"})
        assert summary["total"] == summary["distinct_targets"] == 1
        assert summary["items"][0]["distinct_compounds"] == 1
        assert summary["sources"] == [{"source": "TEST", "associations": 1}]
        for filters in ({"source": "other"}, {"activity_type": "KD"}, {"activity_type": "IC50", "max_exact_value_nm": 20}):
            assert tools.execute("summarize_herb_targets", {"herb_id": herbs[0], **filters})["total"] == 0
    with service.request_scope(v2):
        second = tools.execute("compare_many_herbs", {"herb_ids": herbs, "limit": 1})
        assert second["total"] == 2 and second["truncated"]
        for result in (intersection, summary):
            citation = result["citations"][0]
            assert service.get_evidence(citation["id"]) == citation
