"""OpenTelemetry tracing: one server span per request, one child span per stage.

Deliberate choices:
  * httpx is NOT auto-instrumented: that would add a traceparent header to every
    provider request and leak internal trace IDs to third parties. The manual
    gw.provider.attempt spans carry the same information.
  * Spans are exported on a background thread with a bounded queue. If the
    collector (Jaeger) is down, spans are dropped and a warning is logged;
    requests are never slowed.
  * Span attributes hold IDs, aliases and statuses only, never prompt or
    response text.
"""

import socket

from opentelemetry import trace

_tracer = trace.get_tracer("llm-gateway")  # no-op until a provider is installed


def stage(name: str, **attrs):
    """``with stage("cache.lookup"):`` -> a child span named gw.cache.lookup."""
    return _tracer.start_as_current_span(f"gw.{name}", attributes=attrs or None)


def setup_tracing(app, settings):
    """Install the tracer provider and instrument the app. Returns the provider
    (call .shutdown() on exit to flush), or None when tracing is disabled."""
    if not settings.otel_enabled:
        return None

    # Imported here so a disabled gateway doesn't pay for the SDK.
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

    provider = TracerProvider(
        resource=Resource.create(
            {"service.name": "llm-gateway", "service.instance.id": socket.gethostname()}
        ),
        sampler=ParentBased(TraceIdRatioBased(settings.otel_sample_ratio)),
    )
    provider.add_span_processor(
        BatchSpanProcessor(
            OTLPSpanExporter(
                endpoint=settings.otel_exporter_otlp_endpoint.rstrip("/") + "/v1/traces"
            ),
            max_queue_size=2048,
            schedule_delay_millis=2000,
            export_timeout_millis=5000,
        )
    )
    trace.set_tracer_provider(provider)
    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=provider,
        excluded_urls="/health,/docs,/openapi.json",
        exclude_spans=["receive", "send"],
    )
    return provider
