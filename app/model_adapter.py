"""Bounded OpenAI-compatible model adapter.

The core application is usable without this module's optional provider.  The
adapter deliberately raises on provider failures; callers must explicitly
choose a deterministic/offline response and mark it as degraded.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from app import observability


class ModelAdapterError(RuntimeError):
    """Base error for provider, contract, and budget failures."""


class BudgetExceeded(ModelAdapterError):
    pass


class CircuitOpen(ModelAdapterError):
    pass


@dataclass(frozen=True)
class ModelConfig:
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    timeout_seconds: float = 25.0
    max_retries: int = 2
    max_tokens: int = 1800
    max_cost_usd: float = 0.50
    max_concurrency: int = 4
    circuit_failures: int = 3
    circuit_cooldown_seconds: float = 30.0
    input_cost_per_1k: float = 0.0
    output_cost_per_1k: float = 0.0

    @classmethod
    def from_env(cls) -> "ModelConfig":
        def number(name: str, default: float, cast=float):
            try:
                return cast(os.getenv(name, str(default)))
            except (TypeError, ValueError):
                return cast(default)

        return cls(
            base_url=os.getenv("LLM_BASE_URL", "").rstrip("/"),
            model=os.getenv("LLM_MODEL", ""),
            api_key=os.getenv("LLM_API_KEY", ""),
            timeout_seconds=max(0.1, number("LLM_TIMEOUT_SECONDS", 25.0)),
            max_retries=max(0, number("LLM_MAX_RETRIES", 2, int)),
            max_tokens=max(1, number("LLM_MAX_TOKENS", 1800, int)),
            max_cost_usd=max(0.0, number("LLM_MAX_COST_USD", 0.50)),
            max_concurrency=max(1, number("LLM_MAX_CONCURRENCY", 4, int)),
            circuit_failures=max(1, number("LLM_CIRCUIT_FAILURES", 3, int)),
            circuit_cooldown_seconds=max(0.1, number("LLM_CIRCUIT_COOLDOWN_SECONDS", 30.0)),
            input_cost_per_1k=max(0.0, number("LLM_INPUT_COST_PER_1K", 0.0)),
            output_cost_per_1k=max(0.0, number("LLM_OUTPUT_COST_PER_1K", 0.0)),
        )


@dataclass
class AdapterResult:
    payload: dict[str, Any]
    operation: str
    elapsed_ms: float
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    degraded: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


class ModelAdapter:
    """Small synchronous adapter with retry, concurrency, budget, and breaker.

    The object is intentionally dependency-light so it can be used by the
    offline test suite.  It never writes prompts, responses, or API keys to
    logs or the audit store.
    """

    def __init__(self, config: ModelConfig | None = None, *, client: httpx.Client | None = None):
        self.config = config or ModelConfig.from_env()
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=self.config.timeout_seconds, follow_redirects=False,
            limits=httpx.Limits(max_connections=self.config.max_concurrency,
                                max_keepalive_connections=self.config.max_concurrency),
        )
        self._semaphore = threading.BoundedSemaphore(self.config.max_concurrency)
        self._lock = threading.Lock()
        self._failure_count = 0
        self._opened_at = 0.0
        self.total_cost_usd = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.config.base_url and self.config.model and self.config.api_key)

    def _check_circuit(self) -> None:
        with self._lock:
            if self._opened_at and time.monotonic() - self._opened_at < self.config.circuit_cooldown_seconds:
                raise CircuitOpen("model provider circuit is open")
            if self._opened_at:
                self._opened_at = 0.0
                self._failure_count = 0

    def _failure(self) -> None:
        with self._lock:
            self._failure_count += 1
            if self._failure_count >= self.config.circuit_failures:
                self._opened_at = time.monotonic()

    def _success(self) -> None:
        with self._lock:
            self._failure_count = 0

    def _request(self, operation: str, path: str, body: dict[str, Any], *, timeout: float | None = None) -> AdapterResult:
        kind = "embedding" if operation == "embedding" else "generation" if operation == "chat" else "retriever"
        with observability.span("model." + operation, kind, operation=operation) as note:
            result = self._perform_request(operation, path, body, timeout=timeout)
            estimate = result.cost_usd if self.config.input_cost_per_1k or self.config.output_cost_per_1k else None
            note(status="ok", input_tokens=result.input_tokens, output_tokens=result.output_tokens, cost_usd=estimate)
            return result

    def _perform_request(self, operation: str, path: str, body: dict[str, Any], *, timeout: float | None = None) -> AdapterResult:
        if not self.configured:
            raise ModelAdapterError("model adapter is not configured")
        self._check_circuit()
        started = time.perf_counter()
        headers = {"Authorization": "Bearer " + self.config.api_key, "Content-Type": "application/json"}
        last_error: Exception | None = None
        acquired = self._semaphore.acquire(timeout=max(0.01, timeout or self.config.timeout_seconds))
        if not acquired:
            raise BudgetExceeded("model concurrency budget exceeded")
        try:
            for attempt in range(self.config.max_retries + 1):
                try:
                    remaining = (timeout or self.config.timeout_seconds) - (time.perf_counter() - started)
                    if remaining <= 0:
                        raise BudgetExceeded("model request deadline exceeded")
                    request_options = {"headers": headers, "json": body}
                    if isinstance(self._client, httpx.Client):
                        request_options["timeout"] = remaining
                    response = self._client.post(self.config.base_url + path, **request_options)
                    if response.status_code == 429 or response.status_code >= 500:
                        raise httpx.HTTPStatusError("retryable model response", request=response.request, response=response)
                    response.raise_for_status()
                    payload = response.json()
                    if not isinstance(payload, dict):
                        raise ModelAdapterError("provider returned a non-object response")
                    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
                    input_tokens = int(usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0)
                    output_tokens = int(usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0)
                    cost = (input_tokens / 1000) * self.config.input_cost_per_1k + (output_tokens / 1000) * self.config.output_cost_per_1k
                    with self._lock:
                        if self.total_cost_usd + cost > self.config.max_cost_usd:
                            raise BudgetExceeded("model cost budget exceeded")
                        self.total_cost_usd += cost
                    self._success()
                    return AdapterResult(payload=payload, operation=operation,
                        elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                        input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost)
                except BudgetExceeded:
                    raise
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    last_error = exc
                    self._failure()
                    if attempt >= self.config.max_retries:
                        break
                    remaining = (timeout or self.config.timeout_seconds) - (time.perf_counter() - started)
                    if remaining <= 0:
                        raise BudgetExceeded("model request deadline exceeded")
                    time.sleep(min(2.0, 0.2 * (2**attempt), remaining))
            raise ModelAdapterError(f"{operation} provider request failed") from last_error
        finally:
            self._semaphore.release()

    def chat(self, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None = None,
             temperature: float = 0.0, max_tokens: int | None = None,
             timeout: float | None = None) -> AdapterResult:
        if not isinstance(messages, list) or not messages:
            raise ModelAdapterError("messages must be a non-empty list")
        body: dict[str, Any] = {"model": self.config.model, "messages": messages,
                                "temperature": temperature, "max_tokens": min(max_tokens or self.config.max_tokens, self.config.max_tokens)}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        return self._request("chat", "/chat/completions", body,
                             timeout=max(0.05, float(timeout)) if timeout is not None else None)

    def embed(self, inputs: str | list[str], *, dimensions: int | None = None) -> AdapterResult:
        values = [inputs] if isinstance(inputs, str) else inputs
        if not values or any(not isinstance(value, str) or not value for value in values):
            raise ModelAdapterError("embedding input must contain non-empty strings")
        body: dict[str, Any] = {"model": self.config.model, "input": values}
        if dimensions:
            body["dimensions"] = int(dimensions)
        return self._request("embedding", "/embeddings", body)

    def rerank(self, query: str, documents: list[str], *, top_n: int = 10) -> AdapterResult:
        if not query or not documents:
            raise ModelAdapterError("rerank requires a query and documents")
        body = {"model": self.config.model, "query": query, "documents": documents, "top_n": max(1, min(top_n, len(documents)))}
        return self._request("rerank", "/rerank", body)

    @staticmethod
    def degraded(operation: str, reason: str, payload: dict[str, Any] | None = None) -> AdapterResult:
        """Create an explicitly marked offline/degraded result."""
        return AdapterResult(payload=payload or {}, operation=operation, elapsed_ms=0.0,
                             degraded=True, metadata={"reason": reason})

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


_shared_adapters: dict[ModelConfig, ModelAdapter] = {}
_shared_adapters_lock = threading.Lock()


def shared_model_adapter(config: ModelConfig | None = None) -> ModelAdapter:
    """Return one adapter per provider configuration for the process lifetime."""
    config = config or ModelConfig.from_env()
    with _shared_adapters_lock:
        adapter = _shared_adapters.get(config)
        if adapter is None:
            adapter = _shared_adapters[config] = ModelAdapter(config)
        return adapter


def close_shared_model_adapters() -> None:
    with _shared_adapters_lock:
        adapters = list(_shared_adapters.values())
        _shared_adapters.clear()
    for adapter in adapters:
        adapter.close()
