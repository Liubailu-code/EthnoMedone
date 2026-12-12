"""Explicit external encoding of a bounded user query, never of source excerpts."""
import hashlib
import json
from dataclasses import dataclass

from pydantic import ValidationError

from app.config import valid_provider_base_url
from app.guards import inspect_input
from app.hybrid_retrieval import QueryEmbedding, RetrievalUnavailable
from app.model_adapter import ModelAdapter, ModelAdapterError, ModelConfig, shared_model_adapter
from app.settings import env_flag, env_text, provider_values


def provider_fingerprint(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class QueryEncoder:
    adapter: ModelAdapter
    model_revision: str
    dimensions: int

    def binding(self) -> dict:
        config = self.adapter.config
        return {"model_revision": self.model_revision, "dimensions": self.dimensions,
                "provider_sha256": provider_fingerprint(config.base_url, config.model, self.model_revision, self.dimensions)}

    def encode(self, query: str) -> QueryEmbedding:
        if not inspect_input(query).allowed or len(query) > 300:
            raise RetrievalUnavailable("Query is not eligible for embedding")
        try:
            payload = self.adapter.embed(query, dimensions=self.dimensions).payload
            rows = payload.get("data")
            if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
                    or type(rows[0].get("index")) is not int or rows[0]["index"] != 0):
                raise ValueError
            vector = rows[0].get("embedding")
            if not isinstance(vector, list) or len(vector) != self.dimensions:
                raise ValueError
            return QueryEmbedding(model_revision=self.model_revision, query_vector=vector)
        except (ModelAdapterError, ValidationError, ValueError):
            raise RetrievalUnavailable("Query embedding provider request or vector validation failed") from None


def configured_encoder() -> QueryEncoder:
    if not env_flag("ETHNOMED_QUERY_EMBEDDING_ENABLED"):
        raise RetrievalUnavailable("External query embedding is not enabled")
    values = provider_values("EMBEDDING")
    revision = env_text("EMBEDDING_MODEL_REVISION").strip()
    try:
        dimensions = int(env_text("EMBEDDING_DIMENSIONS", ""))
        if (not valid_provider_base_url(values["base_url"]) or not values["model"] or not values["api_key"]
                or not 1 <= len(revision) <= 160 or not 1 <= dimensions <= 4096):
            raise ValueError
    except ValueError:
        raise RetrievalUnavailable("Query embedding provider or model revision is not configured") from None
    config = ModelConfig(**values, max_retries=0, timeout_seconds=6.0)
    return QueryEncoder(shared_model_adapter(config), revision, dimensions)
