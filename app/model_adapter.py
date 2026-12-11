"""Bounded OpenAI-compatible model adapter.

The core application is usable without this module's optional provider.  The
adapter deliberately raises on provider failures; callers must explicitly
choose a deterministic/offline response and mark it as degraded.
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import httpx

from app import observability
from app.config import valid_provider_base_url
from app.settings import env_number, provider_values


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
    window_max_cost_usd: float = 0.50
    cost_window_seconds: float = 3600.0
    max_concurrency: int = 4
    circuit_failures: int = 3
    circuit_cooldown_seconds: float = 30.0
    input_cost_per_1k: float = 0.0
    output_cost_per_1k: float = 0.0

    @classmethod
    def from_env(cls) -> "ModelConfig":
        return cls(
            **provider_values("LLM"),
            timeout_seconds=max(0.1, env_number("LLM_TIMEOUT_SECONDS", 25.0, float)),
            max_retries=max(0, env_number("LLM_MAX_RETRIES", 2, int)),
            max_tokens=max(1, env_number("LLM_MAX_TOKENS", 1800, int)),
            max_cost_usd=max(0.0, env_number("LLM_MAX_COST_USD", 0.50, float)),
            window_max_cost_usd=max(0.0, env_number("LLM_WINDOW_MAX_COST_USD", 0.50, float)),
            cost_window_seconds=max(1.0, env_number("LLM_COST_WINDOW_SECONDS", 3600.0, float)),
            max_concurrency=max(1, env_number("LLM_MAX_CONCURRENCY", 4, int)),
            circuit_failures=max(1, env_number("LLM_CIRCUIT_FAILURES", 3, int)),
            circuit_cooldown_seconds=max(0.1, env_number("LLM_CIRCUIT_COOLDOWN_SECONDS", 30.0, float)),
            input_cost_per_1k=max(0.0, env_number("LLM_INPUT_COST_PER_1K", 0.0, float)),
            output_cost_per_1k=max(0.0, env_number("LLM_OUTPUT_COST_PER_1K", 0.0, float)),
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


def _usage_tokens(usage: dict[str, Any], primary: str, alternate: str) -> int | None:
    count = usage.get(primary, usage.get(alternate))
    if type(count) is int and 0 <= count <= 10**12:
        return count
    return None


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
            timeout=self.config.timeout_seconds,
            follow_redirects=False,
            limits=httpx.Limits(
                max_connections=self.config.max_concurrency, max_keepalive_connections=self.config.max_concurrency
            ),
        )
        self._semaphore = threading.BoundedSemaphore(self.config.max_concurrency)
        self._lock = threading.Lock()
        self._failure_count = 0
        self._opened_at = 0.0
        self._cost_history: deque[tuple[float, float]] = deque()
        self._window_cost = 0.0
        self._reserved_cost = 0.0

    @property
    def configured(self) -> bool:
        return bool(
            self.config.model.strip() and self.config.api_key.strip() and valid_provider_base_url(self.config.base_url)
        )

    def _expire_costs(self, now: float) -> None:
        cutoff = now - self.config.cost_window_seconds
        while self._cost_history and self._cost_history[0][0] <= cutoff:
            _, cost = self._cost_history.popleft()
            self._window_cost -= cost
        if not self._cost_history:
            self._window_cost = 0.0

    @property
    def total_cost_usd(self) -> float:
        """Recorded cost in the current sliding window."""
        with self._lock:
            self._expire_costs(time.monotonic())
            return self._window_cost

    def _reserve_cost(self, estimate: float, request_cost: float, cost_limit: float) -> None:
        if request_cost + estimate > cost_limit:
            raise BudgetExceeded("model request cost budget exceeded")
        with self._lock:
            self._expire_costs(time.monotonic())
            if self._window_cost + self._reserved_cost + estimate > self.config.window_max_cost_usd:
                raise BudgetExceeded("model window cost budget exceeded")
            self._reserved_cost += estimate

    def _settle_cost(self, estimate: float, cost: float) -> bool:
        with self._lock:
            now = time.monotonic()
            self._expire_costs(now)
            self._reserved_cost = max(0.0, self._reserved_cost - estimate)
            if cost:
                self._window_cost += cost
                self._cost_history.append((now, cost))
            return self._window_cost > self.config.window_max_cost_usd

    def _token_cost(self, inputs: int, outputs: int) -> float:
        return (inputs * self.config.input_cost_per_1k + outputs * self.config.output_cost_per_1k) / 1000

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

    def _request(
        self,
        operation: str,
        path: str,
        body: dict[str, Any],
        *,
        timeout: float | None = None,
        cost_limit_usd: float | None = None,
    ) -> AdapterResult:
        kind = "embedding" if operation == "embedding" else "generation" if operation == "chat" else "retriever"
        with observability.span("model." + operation, kind, operation=operation) as note:
            result = self._perform_request(operation, path, body, timeout=timeout, cost_limit_usd=cost_limit_usd)
            estimate = result.cost_usd if self.config.input_cost_per_1k or self.config.output_cost_per_1k else None
            note(status="ok", input_tokens=result.input_tokens, output_tokens=result.output_tokens, cost_usd=estimate)
            return result

    def _perform_request(
        self,
        operation: str,
        path: str,
        body: dict[str, Any],
        *,
        timeout: float | None = None,
        cost_limit_usd: float | None = None,
    ) -> AdapterResult:
        if not self.configured:
            raise ModelAdapterError("model adapter is not configured")
        started = time.perf_counter()
        deadline = started + (timeout if timeout is not None else self.config.timeout_seconds)
        headers = {"Authorization": "Bearer " + self.config.api_key, "Content-Type": "application/json"}
        acquired = self._semaphore.acquire(timeout=max(0.0, deadline - time.perf_counter()))
        if not acquired:
            raise BudgetExceeded("model concurrency budget exceeded")
        try:
            cost_limit = (
                self.config.max_cost_usd if cost_limit_usd is None else min(cost_limit_usd, self.config.max_cost_usd)
            )
            return self._attempts(operation, path, body, headers, started, deadline, cost_limit)
        finally:
            self._semaphore.release()

    def _attempts(
        self,
        operation: str,
        path: str,
        body: dict[str, Any],
        headers: dict[str, str],
        started: float,
        deadline: float,
        cost_limit: float,
    ) -> AdapterResult:
        # The encoded input size provides a conservative estimate without a provider-specific tokenizer.
        estimated_inputs = (
            len(json.dumps(body, ensure_ascii=False).encode("utf-8")) if self.config.input_cost_per_1k else 0
        )
        estimated_outputs = body.get("max_tokens", 0)
        estimate = self._token_cost(estimated_inputs, estimated_outputs)
        request_cost = 0.0
        for attempt in range(self.config.max_retries + 1):
            last_error = None
            self._check_circuit()
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                raise BudgetExceeded("model request deadline exceeded")
            self._reserve_cost(estimate, request_cost, cost_limit)
            # Transport failures can occur after the provider started processing a request.
            cost = estimate
            try:
                request_options: dict[str, Any] = {"headers": headers, "json": body}
                if isinstance(self._client, httpx.Client):
                    request_options["timeout"] = remaining
                response = self._client.post(self.config.base_url.rstrip("/") + path, **request_options)
                if not 200 <= response.status_code < 300:
                    cost = 0.0
                    if response.status_code == 429 or 500 <= response.status_code < 600:
                        response.raise_for_status()
                    raise ModelAdapterError(f"{operation} provider rejected the request (HTTP {response.status_code})")
                if len(response.content) > 1_000_000:
                    raise ModelAdapterError("model provider response exceeds size limit")
                payload = response.json()
                if not isinstance(payload, dict):
                    raise ValueError("provider returned a non-object response")
                usage = payload.get("usage")
                if not isinstance(usage, dict):
                    usage = {}
                inputs = _usage_tokens(usage, "prompt_tokens", "input_tokens")
                outputs = _usage_tokens(usage, "completion_tokens", "output_tokens")
                cost = self._token_cost(
                    estimated_inputs if inputs is None else inputs, estimated_outputs if outputs is None else outputs
                )
            except (httpx.TransportError, httpx.HTTPStatusError, ValueError) as exc:
                last_error = exc
                self._failure()
            else:
                self._success()
            finally:
                over_window = self._settle_cost(estimate, cost)
                request_cost += cost
            if request_cost > cost_limit or over_window:
                raise BudgetExceeded("model cost budget exceeded")
            if last_error is None:
                return AdapterResult(
                    payload=payload,
                    operation=operation,
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                    input_tokens=inputs or 0,
                    output_tokens=outputs or 0,
                    cost_usd=request_cost,
                )
            if attempt < self.config.max_retries:
                time.sleep(max(0.0, min(2.0, 0.2 * (2**attempt), deadline - time.perf_counter())))
        raise ModelAdapterError(f"{operation} provider request failed") from last_error

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        timeout: float | None = None,
        cost_limit_usd: float | None = None,
    ) -> AdapterResult:
        if not isinstance(messages, list) or not messages:
            raise ModelAdapterError("messages must be a non-empty list")
        body: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max(1, min(max_tokens or self.config.max_tokens, self.config.max_tokens)),
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        return self._request(
            "chat",
            "/chat/completions",
            body,
            timeout=max(0.05, float(timeout)) if timeout is not None else None,
            cost_limit_usd=cost_limit_usd,
        )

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
        body = {
            "model": self.config.model,
            "query": query,
            "documents": documents,
            "top_n": max(1, min(top_n, len(documents))),
        }
        return self._request("rerank", "/rerank", body)

    @staticmethod
    def degraded(operation: str, reason: str, payload: dict[str, Any] | None = None) -> AdapterResult:
        """Create an explicitly marked offline/degraded result."""
        return AdapterResult(
            payload=payload or {}, operation=operation, elapsed_ms=0.0, degraded=True, metadata={"reason": reason}
        )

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
