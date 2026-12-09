import json

import httpx
import pytest

from app import query_embeddings
from app.hybrid_retrieval import RetrievalUnavailable
from app.model_adapter import ModelAdapter, ModelConfig
from app.query_embeddings import QueryEncoder


def test_only_configured_opt_in_advertises_query_encoding(monkeypatch):
    for key, value in {"EMBEDDING_BASE_URL": "https://fixture.invalid/v1", "EMBEDDING_MODEL": "encoder",
                       "EMBEDDING_MODEL_REVISION": "approved-v1", "EMBEDDING_API_KEY": "test-key",
                       "EMBEDDING_DIMENSIONS": "2"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("ETHNOMED_QUERY_EMBEDDING_ENABLED", raising=False)
    with pytest.raises(RetrievalUnavailable, match="not enabled"):
        query_embeddings.configured_encoder()
    monkeypatch.setenv("ETHNOMED_QUERY_EMBEDDING_ENABLED", "1")
    binding = query_embeddings.configured_encoder().binding()
    assert binding["model_revision"] == "approved-v1" and binding["dimensions"] == 2
    assert set(binding) == {"model_revision", "dimensions", "provider_sha256"}
    monkeypatch.setenv("EMBEDDING_BASE_URL", "http://fixture.invalid/v1")
    with pytest.raises(RetrievalUnavailable, match="not configured"):
        query_embeddings.configured_encoder()


@pytest.mark.parametrize("rows", [[], [{"index": 0, "embedding": [1.0]}],
    [{"index": False, "embedding": [1.0, 0.0]}], [{"index": 0, "embedding": [0.0, 0.0]}],
    [{"index": 0, "embedding": [True, 0.0]}], [{"index": 0, "embedding": ["1", 0.0]}]])
def test_invalid_embeddings_are_not_used_and_restricted_queries_never_sent(rows):
    calls = []

    def respond(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"data": rows})

    config = ModelConfig(base_url="https://fixture.invalid/v1", model="encoder", api_key="test-key")
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        encoder = QueryEncoder(ModelAdapter(config, client=client), "approved-v1", 2)
        with pytest.raises(RetrievalUnavailable, match="not eligible"):
            encoder.encode("what dosage should I take?")
        assert not calls
        with pytest.raises(RetrievalUnavailable, match="vector validation failed"):
            encoder.encode("research sources")
    assert calls == [{"model": "encoder", "input": ["research sources"], "dimensions": 2}]
