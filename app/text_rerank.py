"""Opt-in reranking of bounded excerpts, never of the whole corpus."""
import math
from typing import NamedTuple

from app.config import valid_provider_base_url
from app.model_adapter import ModelAdapter, ModelAdapterError, ModelConfig, shared_model_adapter
from app.settings import env_flag, env_text, provider_values

MAX_CANDIDATES = 20


class RerankUnavailable(RuntimeError):
    pass


class Reranker(NamedTuple):
    adapter: ModelAdapter
    price_per_search_unit: float | None = None

    def rank(self, query: str, candidates: list[dict], limit: int) -> tuple[list[dict], dict]:
        if len(candidates) > MAX_CANDIDATES or not 1 <= limit <= MAX_CANDIDATES:
            raise RerankUnavailable("Rerank candidate budget exceeded")
        if not candidates:
            return [], {"status": "no_candidates", "candidate_count": 0, "estimated_cost_usd": 0.0}
        top_n = min(limit, len(candidates))
        try:
            response = self.adapter.rerank(query, [row["text"] for row in candidates], top_n=top_n)
        except ModelAdapterError:
            raise RerankUnavailable("Rerank provider request failed") from None
        results = response.payload.get("results")
        if not isinstance(results, list) or len(results) != top_n:
            raise RerankUnavailable("Rerank provider returned an invalid result count")
        indices = [row.get("index") if isinstance(row, dict) else None for row in results]
        if any(type(index) is not int or not 0 <= index < len(candidates) for index in indices) or len(set(indices)) != top_n:
            raise RerankUnavailable("Rerank provider returned invalid candidate positions")
        meta = response.payload.get("meta")
        billed = meta.get("billed_units") if isinstance(meta, dict) else None
        units = billed.get("search_units") if isinstance(billed, dict) else None
        if type(units) not in (int, float) or not 0 <= units <= 1_000_000:
            units = None
        cost = None if units is None or self.price_per_search_unit is None else units * self.price_per_search_unit
        return [candidates[index] for index in indices], {
            "status": "applied", "candidate_count": len(candidates), "billed_search_units": units,
            "estimated_cost_usd": cost,
        }


def configured_reranker() -> Reranker:
    if not env_flag("ETHNOMED_RERANK_ENABLED"):
        raise RerankUnavailable("External reranking is not enabled")
    try:
        raw_price = env_text("RERANK_COST_PER_SEARCH_UNIT_USD", "").strip()
        price = float(raw_price) if raw_price else None
        if price is not None and (not math.isfinite(price) or not 0 <= price <= 1_000_000):
            raise ValueError
    except ValueError:
        raise RerankUnavailable("Invalid rerank price configuration") from None
    config = ModelConfig(**provider_values("RERANK"), max_retries=0, timeout_seconds=8.0)
    if not valid_provider_base_url(config.base_url) or not config.model or not config.api_key:
        raise RerankUnavailable("Rerank provider is not configured")
    return Reranker(shared_model_adapter(config), price)
