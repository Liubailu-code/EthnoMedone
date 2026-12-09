"""Opt-in OTLP tracing. Never attach request bodies or exceptions to spans."""
import math
import os
import re
from contextlib import contextmanager
from functools import lru_cache
from logging import getLogger

from app.config import valid_provider_base_url

_logger = getLogger(__name__)
_KINDS = {"agent": "agent", "chain": "chain", "tool": "tool", "retriever": "retriever",
          "generation": "generation", "embedding": "embedding", "guardrail": "guardrail"}
_NUMERIC = {"input_tokens", "output_tokens", "cost_usd", "tool_calls", "citation_count", "scope_chunks"}
_CODES = {"mode", "status", "guard", "engine", "backend", "operation", "degraded", "phase", "strategy", "tool"}
_USAGE = {"input_tokens": "gen_ai.usage.input_tokens", "output_tokens": "gen_ai.usage.output_tokens",
          "cost_usd": "gen_ai.usage.cost"}
_CODE = re.compile(r"[a-zA-Z0-9_-]{1,80}\Z")


def attributes(values):
    result = {}
    for key, value in values.items():
        if key in _NUMERIC and type(value) in (int, float) and 0 <= value <= 1e12 and math.isfinite(value):
            result[_USAGE.get(key, "ethnomed." + key)] = value
        if key in _CODES and (type(value) is bool or isinstance(value, str) and _CODE.fullmatch(value)):
            result["ethnomed." + key] = value
    return result


@lru_cache(maxsize=1)
def _tracer():
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "").strip()
    if not endpoint or not valid_provider_base_url(endpoint):
        _logger.warning("EthnoMedOne telemetry has no valid OTLP trace endpoint")
        return None
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.trace.sampling import ALWAYS_ON

        # A private provider excludes unrelated auto-instrumentation (HTTP/DB payloads).
        provider = TracerProvider(resource=Resource({"service.name": "ethnomedone"}), sampler=ALWAYS_ON)
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, timeout=3),
                                                       max_queue_size=512, max_export_batch_size=64))
        return provider.get_tracer("ethnomedone")
    except (ImportError, ValueError, RuntimeError):
        _logger.warning("EthnoMedOne OTLP instrumentation is unavailable; check the observability extra and configuration")
        return None


@contextmanager
def span(name, kind, *, run_id=None, **fields):
    tracer = _tracer() if os.getenv("ETHNOMED_TELEMETRY_ENABLED") == "1" else None
    if tracer is None:
        yield lambda **_: None
        return
    from opentelemetry import context, trace

    parent = trace.get_current_span()
    active_id = context.get_value(_RUN_KEY)
    if run_id is None:
        run_id = active_id
    attrs = {**attributes(fields), "langfuse.observation.type": _KINDS[kind]}
    inherited = context.get_current() if active_id == run_id and parent.get_span_context().is_valid else context.Context()
    if isinstance(run_id, str) and re.fullmatch(r"[0-9a-f]{32}", run_id):
        attrs["langfuse.session.id"] = run_id
        attrs["langfuse.trace.metadata.run_id"] = run_id
    with tracer.start_as_current_span(name, context=inherited, attributes=attrs, record_exception=False,
                                      set_status_on_exception=False) as current:
        token = context.attach(context.set_value(_RUN_KEY, run_id))
        try:
            yield lambda **values: current.set_attributes(attributes(values))
        except Exception:
            current.set_status(trace.StatusCode.ERROR)
            raise
        finally:
            context.detach(token)


# Keys are unique to this instrumentation, even with a global OTel provider present.
_RUN_KEY = "ethnomedone.private_observability_run_id"
