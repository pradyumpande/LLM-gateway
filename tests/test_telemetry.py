import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from app import telemetry


@pytest.fixture
def spans(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(telemetry, "_tracer", provider.get_tracer("test"))
    return exporter


def test_stage_names_span_and_nests_children(spans):
    async def work():
        with telemetry.stage("cache.lookup"):
            with telemetry.stage("cache.embed"):
                await asyncio.sleep(0)

    asyncio.run(work())

    embed, lookup = spans.get_finished_spans()
    assert (embed.name, lookup.name) == ("gw.cache.embed", "gw.cache.lookup")
    assert embed.parent.span_id == lookup.context.span_id


def test_failed_provider_attempt_is_marked_as_error(spans):
    with pytest.raises(RuntimeError):
        with telemetry.stage("provider.attempt", alias="cheap-a", provider="mock-a"):
            raise RuntimeError("upstream 503")

    [span] = spans.get_finished_spans()
    assert span.attributes == {"alias": "cheap-a", "provider": "mock-a"}
    assert span.status.status_code is StatusCode.ERROR
    assert span.events[0].name == "exception"


def test_setup_tracing_is_a_no_op_when_disabled():
    assert telemetry.setup_tracing(FastAPI(), SimpleNamespace(otel_enabled=False)) is None
