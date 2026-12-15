import asyncio
import time as _time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.errors import openai_error
from app.middleware import ObservabilityMiddleware


class FakeUsage:
    def __init__(self):
        self.records = []

    def log(self, rec):
        self.records.append(rec)
        return True


class Body(BaseModel):
    model: str


def _app():
    app = FastAPI()
    app.add_middleware(ObservabilityMiddleware)
    app.state.usage = FakeUsage()

    @app.post("/v1/ok")
    async def ok(request: Request, background: BackgroundTasks):
        st = request.state
        st.team_id, st.key_id = 7, 3
        st.model_requested, st.model_used, st.provider = "auto", "cheap-a", "prov"
        st.prompt_tokens, st.completion_tokens = 10, 5
        st.cost_usd = Decimal("0.0012345678")
        st.provider_ms, st.attempts, st.fallback_chain = 20, 1, "cheap-a:200"
        st.pii_masked_count = 2
        background.add_task(asyncio.sleep, 0.3)  # must not count as latency
        return {"ok": True}

    @app.post("/v1/denied")
    async def denied():
        return openai_error(401, "nope", "invalid_request_error", "invalid_api_key")

    @app.post("/v1/validated")
    async def validated(body: Body):
        return body

    @app.post("/v1/stream")
    async def stream(request: Request):
        request.state.stream = True
        request.state.provider_ms = None
        return {"ok": True}

    @app.post("/v1/boom")
    async def boom():
        raise RuntimeError("crash")

    @app.get("/health")
    async def health():
        return {"ok": True}

    return app


def test_success_builds_usage_record_without_background_time():
    app = _app()
    with TestClient(app) as client:
        response = client.post("/v1/ok")

    assert response.status_code == 200
    assert response.headers["X-PII-Masked"] == "2"
    [rec] = app.state.usage.records
    assert rec.request_id == response.headers["X-Request-Id"]
    assert (rec.team_id, rec.key_id, rec.model_used, rec.status) == (7, 3, "cheap-a", 200)
    assert rec.cost_usd == Decimal("0.001235")
    assert rec.latency_ms < 300  # background task excluded
    assert rec.overhead_ms == max(0, rec.latency_ms - 20)
    assert rec.error_code is None and rec.stream is False and rec.trace_id is None


def test_error_code_comes_from_gateway_error_header():
    app = _app()
    with TestClient(app) as client:
        response = client.post("/v1/denied")

    assert response.headers["X-Gateway-Error"] == "invalid_api_key"
    [rec] = app.state.usage.records
    assert (rec.status, rec.team_id, rec.error_code) == (401, None, "invalid_api_key")


def test_validation_error_and_crash_get_error_codes():
    app = _app()
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post("/v1/validated", json={}).status_code == 422
        assert client.post("/v1/boom").status_code == 500

    validation, crash = app.state.usage.records
    assert validation.error_code == "validation_error"
    assert (crash.status, crash.error_code) == (500, "internal_error")


def test_stream_has_no_overhead():
    app = _app()
    with TestClient(app) as client:
        client.post("/v1/stream")

    [rec] = app.state.usage.records
    assert rec.stream is True and rec.overhead_ms is None


def test_non_v1_paths_are_not_logged_but_get_request_id():
    app = _app()
    with TestClient(app) as client:
        response = client.get("/health")

    assert uuid.UUID(response.headers["X-Request-Id"])
    assert app.state.usage.records == []


@pytest.mark.parametrize(
    ("sent", "echoed"),
    [
        ("abc", False),  # too short
        ("a b", False),  # space
        ("x" * 100, False),  # too long
        ("bad id with spaces!", False),
        ("client-req-0123456789", True),
    ],
)
def test_incoming_request_id_is_echoed_only_when_valid(sent, echoed):
    app = _app()
    with TestClient(app) as client:
        response = client.get("/health", headers={"X-Request-Id": sent})

    assert (response.headers["X-Request-Id"] == sent) is echoed


def test_root_span_gets_gateway_attributes_and_trace_id_header():
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app = _app()
    FastAPIInstrumentor.instrument_app(app, tracer_provider=provider, exclude_spans=["receive", "send"])
    try:
        with TestClient(app) as client:
            response = client.post("/v1/ok")
    finally:
        FastAPIInstrumentor.uninstrument_app(app)

    [root] = [s for s in exporter.get_finished_spans() if s.parent is None]
    assert response.headers["X-Trace-Id"] == format(root.context.trace_id, "032x")
    assert root.attributes["gw.team_id"] == 7
    assert root.attributes["gw.model_used"] == "cheap-a"
    assert root.attributes["gw.status"] == 200
    [rec] = app.state.usage.records
    assert rec.trace_id == response.headers["X-Trace-Id"]


# ---------------------------------------------------------------- record building
# Drive _finish directly: a request.state dict in, a UsageRecord out.


def _build(state, *, status=200, crashed=False, error_header=None, t_end=True):
    usage = FakeUsage()
    scope = {"app": SimpleNamespace(state=SimpleNamespace(usage=usage))}
    t_start = _time.perf_counter() - 0.25  # pretend the request took ~250 ms
    seen = {
        "status": status,
        "error_code": error_header,
        "t_end": _time.perf_counter() if t_end else None,
    }
    ObservabilityMiddleware(None)._finish(
        scope, {"request_id": "rid-12345678", **state},
        datetime.now(timezone.utc), t_start, seen, crashed, None,
    )
    [rec] = usage.records
    return rec


def test_costs_become_six_place_decimals():
    rec = _build({"cost_usd": 0.0012345678, "saved_usd": Decimal("0.5")})
    assert rec.cost_usd == Decimal("0.001235") and isinstance(rec.cost_usd, Decimal)
    assert rec.saved_usd == Decimal("0.500000")
    assert _build({}).cost_usd == Decimal("0.000000")  # missing -> 0, never NULL


def test_long_strings_are_truncated_to_column_limits():
    rec = _build({
        "model_requested": "m" * 300,
        "fallback_chain": "c" * 1000,
        "error_code": "e" * 300,
        "prompt_ref": "p" * 300,
    })
    assert len(rec.model_requested) == 100
    assert len(rec.fallback_chain) == 500
    assert len(rec.error_code) == 100
    assert len(rec.prompt_ref) == 200


def test_overhead_is_latency_minus_provider_time_and_null_for_streams():
    normal = _build({"provider_ms": 100})
    stream = _build({"provider_ms": None, "stream": True})
    assert normal.latency_ms >= 250
    assert normal.overhead_ms == normal.latency_ms - 100
    assert stream.stream is True and stream.overhead_ms is None


def test_status_when_no_response_was_started():
    disconnected = _build({}, status=None, t_end=False)
    crashed = _build({}, status=None, crashed=True, t_end=False)
    assert (disconnected.status, disconnected.error_code) == (499, None)
    assert (crashed.status, crashed.error_code) == (500, "internal_error")


def test_error_code_prefers_state_then_header():
    assert _build({"error_code": "stream_interrupted"}, error_header="x").error_code == "stream_interrupted"
    assert _build({}, status=401, error_header="invalid_api_key").error_code == "invalid_api_key"
    assert _build({}, status=422).error_code == "validation_error"

