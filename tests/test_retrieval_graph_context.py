from contextlib import contextmanager
from types import SimpleNamespace

from app import retrieval_graph_context as context


def _item(chunk, *entities):
    return {"chunk_id": chunk, "entity_ids": list(entities)}


class Row(dict):
    def data(self):
        return dict(self)


def _edge(seed, identifier, subject, object_id):
    return Row(seed_id=seed, relation_id=identifier, predicate="CONTAINS", subject_id=subject, object_id=object_id)


def test_expansion_deduplicates_checks_ledger_and_applies_budgets(monkeypatch):
    edges = [
        _edge("H0000001", "a", "H0000001", "C0000001"),
        _edge("H0000001", "b", "H0000001", "C0000002"),
        _edge("H0000001", "d", "H0000001", "C0000003"),
        _edge("C0000001", "a", "H0000001", "C0000001"),
        _edge("C0000001", "c", "H0000002", "C0000001"),
    ]

    def incidents(query, *, seed_ids, core, probe):
        assert seed_ids == ["H0000001", "C0000001"] and core == "core" and probe == 3
        return edges

    def sources(tx, ids, *, core_release_id, evidence_release_id):
        assert list(ids) == ["a", "b", "c"]
        assert (core_release_id, evidence_release_id) == ("core", "ledger")
        return [
            dict(rid="a", subject_id="H0000001", object_id="C0000001", assertion={"predicate": "CONTAINS"},
                 record={"id": "record-a"}),
            dict(rid="c", subject_id="H0000002", object_id="C9999999", assertion={"predicate": "CONTAINS"},
                 record={"id": "record-c"}),
        ]

    @contextmanager
    def session():
        yield SimpleNamespace(execute_read=lambda read: read(SimpleNamespace(run=incidents)))

    monkeypatch.setattr(context.graph, "session", session)
    monkeypatch.setattr(context.evidence, "representative_records", sources)
    monkeypatch.setattr(context, "MAX_SEEDS", 2)
    monkeypatch.setattr(context, "PER_SEED", 2)
    result = context.related_records([_item("first", "H0000001", "C0000001"), _item("second", "H0000002")],
                                     [], {"core_release_id": "core", "evidence_release_id": "ledger"})
    assert result["truncated"] and len(result["relations"]) == 1
    relation = result["relations"][0]
    assert relation["matched_entity_ids"] == ["H0000001", "C0000001"]
    assert relation["text_chunk_ids"] == ["first"]
    assert relation["evidence_id"].startswith("g:")


def test_missing_ledger_does_not_probe_database_or_expand_co_mentions():
    result = context.related_records([_item("chunk", "H0000001", "C0000001")], ["C0000001"],
                                     {"core_release_id": "core", "evidence_release_id": None})
    assert result["status"] == "evidence_release_unavailable"
    assert result["seed_entity_ids"] == ["C0000001"] and result["relations"] == []
