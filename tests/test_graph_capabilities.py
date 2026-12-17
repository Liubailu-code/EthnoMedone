from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from app import graph, read_context, text_release
from app.main import app
from app.text_indexes import FULLTEXT, VECTOR


@pytest.mark.parametrize("configured,published,fulltext,vector,embeddings,sharing,text_ok,vector_ok", [
    (False, True, True, True, True, True, False, False),
    (True, False, True, True, False, True, False, False),
    (True, True, False, False, False, True, False, False),
    (True, True, True, False, False, True, True, False),
    (True, True, True, True, False, True, True, False),
    (True, True, True, True, True, False, True, True),
    (True, True, True, True, True, True, True, True),
])
def test_status_endpoints_report_current_text_capabilities(
    monkeypatch, tmp_path, configured, published, fulltext, vector, embeddings, sharing, text_ok, vector_ok
):
    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    monkeypatch.setenv("ETHNOMED_AUDIT_DB", str(tmp_path / "audit.sqlite"))
    monkeypatch.delenv("ETHNOMED_AUDIT_DATABASE_URL", raising=False)
    monkeypatch.setenv("ETHNOMED_TEXT_RETRIEVAL", str(int(configured)))
    monkeypatch.setenv("ETHNOMED_AGENT_TEXT_SHARING", str(int(sharing)))
    pinned = read_context.ReadContext("core-1", "evidence-1", "identity-1")
    monkeypatch.setattr(read_context, "resolve", lambda tx: (pinned, {"id": "core-1", "counts_json": "{}"}))

    def release(tx, core):
        assert core == pinned.core_release_id
        return {"id": "text-1", "counts_json": '{"chunks":1}'} if published else None

    monkeypatch.setattr(text_release, "resolve_text", release)

    class Row(dict):
        def data(self):
            return dict(self)

        def single(self):
            return self

    class Session:
        def execute_read(self, fn):
            return fn(self)

        def run(self, query, **params):
            if "SHOW INDEXES" in query:
                indexes = [Row(name=name, state="ONLINE") for name in graph.REQUIRED_INDEXES | {"text_state_id"}]
                if fulltext:
                    indexes.append(Row(name=FULLTEXT, state="ONLINE"))
                indexes.append(Row(name=VECTOR, state="ONLINE" if vector else "POPULATING"))
                return indexes
            if "ChunkEmbedding" in query:
                assert params["id"] == "text-1"
                return Row(complete=embeddings)
            return Row(item={"id": params["id"]})

    @contextmanager
    def session():
        yield Session()

    monkeypatch.setattr(graph, "session", session)
    with TestClient(app, client=("127.0.0.1", 51000)) as client:
        for route in ("/api/ready", "/api/stats", "/api/graph/status"):
            data = client.get(route).json()
            assert data["ready"] is True
            assert data["capabilities"]["text"] is text_ok
            assert data["capabilities"]["vector"] is vector_ok
            info = data["text_retrieval"]
            assert info["configured"] is configured
            assert info["published"] is published
            assert info["text_release_id"] == ("text-1" if published else None)
            assert info["fulltext_index_online"] is fulltext
            assert info["vector_index_online"] is vector
            assert info["sharing_allowed"] is (text_ok and sharing)


def test_stats_only_advertises_existing_staging_directory(monkeypatch, tmp_path):
    from app import service

    monkeypatch.setattr(service, "backend", lambda: "sqlite-baseline")
    monkeypatch.setattr(service, "stats", lambda: {"capabilities": {}, "data_mode": "synthetic"})
    client = TestClient(app, client=("127.0.0.1", 51000))
    monkeypatch.delenv("ETHNOMED_INGEST_ROOT", raising=False)
    assert not client.get("/api/stats").json()["capabilities"]["ingest_staging"]
    staging = tmp_path / "private-staging"
    monkeypatch.setenv("ETHNOMED_INGEST_ROOT", str(staging))
    assert not client.get("/api/stats").json()["capabilities"]["ingest_staging"]
    staging.mkdir()
    response = client.get("/api/stats")
    assert response.json()["capabilities"]["ingest_staging"]
    assert str(staging) not in response.text
    assert client.get("/api/ready").json()["data_mode"] == "synthetic"
