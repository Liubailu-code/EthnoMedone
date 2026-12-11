import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from app import observability
from app.model_adapter import ModelAdapter, ModelConfig


def test_telemetry_disabled_does_not_initialize_a_provider(monkeypatch):
    monkeypatch.delenv("ETHNOMED_TELEMETRY_ENABLED", raising=False)
    monkeypatch.setattr(observability, "_tracer", lambda: pytest.fail("unexpected exporter initialization"))
    with observability.span("check", "chain") as note:
        note(status="ok")


def test_otlp_export_uses_correlated_metadata_and_does_not_capture_content(monkeypatch):
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http.trace_exporter")
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    received = []
    done = threading.Event()

    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.path, self.headers.get("x-langfuse-ingestion-version"), payload))
            self.send_response(200)
            self.end_headers()
            done.set()

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    except PermissionError:
        pytest.skip("test environment prohibits listening on a loopback port")
    with server:
        listener = threading.Thread(target=server.serve_forever, daemon=True)
        listener.start()
        monkeypatch.setenv("ETHNOMED_TELEMETRY_ENABLED", "1")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", f"http://127.0.0.1:{server.server_port}/api/public/otel/v1/traces")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "x-langfuse-ingestion-version=4")
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_COMPRESSION", raising=False)
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_COMPRESSION", raising=False)
        observability.shutdown()
        run_id = "a" * 32
        adapter_config = ModelConfig(base_url="https://fixture.invalid/v1", model="fixture", api_key="opaque-key-marker",
                                     input_cost_per_1k=1.0)
        try:
            with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
                "usage": {"prompt_tokens": 12, "completion_tokens": 3}, "output": "answer-marker",
            }))) as client:
                with observability.span("research.run", "agent", run_id=run_id, question="question-marker") as note:
                    ModelAdapter(adapter_config, client=client).chat([{"role": "user", "content": "excerpt-marker"}])
                    with pytest.raises(RuntimeError):
                        with observability.span("tool.execute", "tool", tool="search_herbs"):
                            raise RuntimeError("exception-message-marker")
                    note(status="completed", query_vector=[1, 2], argument="argument-marker")
            observability.shutdown()
            assert done.wait(5)
        finally:
            server.shutdown()
            listener.join(5)
            observability.shutdown()

    path, version, wire = received[0]
    assert path == "/api/public/otel/v1/traces" and version == "4"
    batch = ExportTraceServiceRequest.FromString(wire)
    spans = {span.name: span for resource in batch.resource_spans for scope in resource.scope_spans for span in scope.spans}
    assert set(spans) == {"research.run", "model.chat", "tool.execute"}
    root = spans["research.run"]
    chat = spans["model.chat"]
    assert chat.trace_id == root.trace_id and chat.parent_span_id == root.span_id
    for span in spans.values():
        fields = {field.key: field.value for field in span.attributes}
        assert fields["langfuse.session.id"].string_value == run_id
    attributes = {field.key: field.value for field in chat.attributes}
    assert attributes["gen_ai.usage.input_tokens"].int_value == 12
    assert attributes["gen_ai.usage.output_tokens"].int_value == 3
    assert attributes["gen_ai.usage.cost"].double_value == pytest.approx(0.012)
    assert not spans["tool.execute"].events and spans["tool.execute"].status.code == 2
    assert b"marker" not in wire and "marker" not in json.dumps(str(batch))
