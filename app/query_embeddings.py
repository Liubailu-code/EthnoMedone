"""Explicit external encoding of a bounded user query, never of source excerpts."""
import hashlib
import json
import os
from dataclasses import dataclass
from functools import lru_cache

from pydantic import ValidationError

from app.guards import inspect_input
from app.hybrid_retrieval import QueryEmbedding, RetrievalUnavailable
from app.config import valid_provider_base_url
from app.model_adapter import ModelAdapter, ModelAdapterError, ModelConfig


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


@lru_cache(maxsize=4)
def _adapter(config: ModelConfig) -> ModelAdapter:
    return ModelAdapter(config)


def configured_encoder() -> QueryEncoder:
    if os.getenv("ETHNOMED_QUERY_EMBEDDING_ENABLED") != "1":
        raise RetrievalUnavailable("External query embedding is not enabled")
    base_url = os.getenv("EMBEDDING_BASE_URL", "").strip().rstrip("/")
    model = os.getenv("EMBEDDING_MODEL", "").strip()
    revision = os.getenv("EMBEDDING_MODEL_REVISION", "").strip()
    key = os.getenv("EMBEDDING_API_KEY", "").strip()
    try:
        dimensions = int(os.getenv("EMBEDDING_DIMENSIONS", ""))
        if (not valid_provider_base_url(base_url) or not model or not key
                or not 1 <= len(revision) <= 160 or not 1 <= dimensions <= 4096):
            raise ValueError
    except ValueError:
        raise RetrievalUnavailable("Query embedding provider or model revision is not configured") from None
    config = ModelConfig(base_url=base_url, model=model, api_key=key, max_retries=0, timeout_seconds=6.0)
    return QueryEncoder(_adapter(config), revision, dimensions)
